"""A legacy receipt event that blocks on open must never freeze the journal scan.

The legacy ``*-complete.json`` compatibility loop reads every pre-partitioning
COMPLETE event for every source. One such file that never returns from ``open``
used to hang the whole mine before any source was processed.
"""

import copy
import json
import shutil
import threading
import time
from pathlib import Path

import pytest

import mempalace.write_receipts as write_receipts_module
from mempalace.miner import legacy_unreadable_report_lines, process_file
from mempalace.write_receipts import ReceiptStore, sha256_bytes

_BOUNDED_SECONDS = 5.0
_TEST_TIMEOUT = 0.2
_STATUS = "legacy-receipt-unreadable"


class _MemoryCollection:
    """Minimal collection with the surface the managed project miner uses."""

    def __init__(self):
        self.rows = {}

    def add(self, **kwargs):
        self.upsert(**kwargs)

    def upsert(self, *, documents, ids, metadatas=None, embeddings=None):
        del embeddings
        resolved = metadatas or [{} for _ in ids]
        for item_id, document, metadata in zip(ids, documents, resolved):
            self.rows[item_id] = (document, dict(metadata or {}))

    def query(self, **kwargs):
        del kwargs
        return {}

    def update(self, *, ids, documents=None, metadatas=None, embeddings=None):
        del embeddings
        for index, item_id in enumerate(ids):
            document, metadata = self.rows[item_id]
            if documents is not None:
                document = documents[index]
            if metadatas is not None:
                metadata = dict(metadatas[index] or {})
            self.rows[item_id] = (document, metadata)

    def get(
        self, *, ids=None, where=None, where_document=None, limit=None, offset=None, include=None
    ):
        del where_document, include
        selected = []
        for item_id, (document, metadata) in self.rows.items():
            if ids is not None and item_id not in ids:
                continue
            if where is not None and not self._matches_where(metadata, where):
                continue
            selected.append((item_id, document, dict(metadata)))
        selected = selected[offset or 0 :]
        if limit is not None:
            selected = selected[:limit]
        return {
            "ids": [row[0] for row in selected],
            "documents": [row[1] for row in selected],
            "metadatas": [row[2] for row in selected],
        }

    def delete(self, *, ids=None, where=None, where_document=None):
        del where_document
        for item_id, (_, metadata) in list(self.rows.items()):
            if ids is not None and item_id not in ids:
                continue
            if where is not None and not self._matches_where(metadata, where):
                continue
            self.rows.pop(item_id)

    def count(self):
        return len(self.rows)

    @classmethod
    def _matches_where(cls, metadata, where):
        if "$and" in where:
            return all(cls._matches_where(metadata, item) for item in where["$and"])
        return all(metadata.get(key) == value for key, value in where.items())


class _BlockingReads:
    """Make ``_read_json`` block on chosen paths until the test releases them."""

    def __init__(self, monkeypatch, *blocked):
        self.blocked = {Path(path) for path in blocked}
        self.release = threading.Event()
        self.attempts = {path: 0 for path in self.blocked}
        real = write_receipts_module._read_json

        def fake(path):
            path = Path(path)
            if path in self.blocked:
                self.attempts[path] += 1
                self.release.wait(60)
                raise OSError("released after the test finished")
            return real(path)

        monkeypatch.setattr(write_receipts_module, "_read_json", fake)
        monkeypatch.setattr(
            write_receipts_module, "_LEGACY_RECEIPT_READ_TIMEOUT_SECONDS", _TEST_TIMEOUT
        )

    def calls(self, path):
        return self.attempts[Path(path)]

    def total(self):
        return sum(self.attempts.values())


@pytest.fixture
def blocking(monkeypatch):
    created = []

    def make(*blocked):
        reads = _BlockingReads(monkeypatch, *blocked)
        created.append(reads)
        return reads

    yield make
    for reads in created:
        reads.release.set()
    deadline = time.monotonic() + _BOUNDED_SECONDS
    for thread in threading.enumerate():
        if thread.name.startswith("mempalace-legacy-receipt-read"):
            thread.join(max(0.0, deadline - time.monotonic()))


def _store(tmp_path):
    store = ReceiptStore(tmp_path / "palace")
    run = store.create_run(caller="test-runner", mode="test", config={"fixture": 1})
    return store, run


def _complete(store, run, locator, payload=b"content"):
    digest = sha256_bytes(payload)
    session = store.begin_source(
        run=run,
        source_locator=locator,
        source_content_hash=digest,
        source_version_hash=digest,
        source_size_bytes=len(payload),
        adapter_name="fixture",
        adapter_version="1",
    )
    session.set_expected(drawers=0)
    return session.complete(disposition="ZERO_OUTPUT")


def _event_path(store, locator):
    identity = store.source_identity(locator)
    partition = store.events_dir / write_receipts_module._digest_value(identity)
    return identity, sorted(partition.rglob("*-complete.json"))


def _to_legacy_layout(store, locator):
    """Move a partitioned COMPLETE to the pre-partitioning layout and repoint its index."""
    identity, (path,) = _event_path(store, locator)
    target = store.events_dir / "legacy-run" / path.parent.name / path.name
    target.parent.mkdir(parents=True)
    shutil.move(str(path), str(target))
    event = json.loads(target.read_text(encoding="utf-8"))
    store.set_current(event, target)
    return identity, target


def _hang_file(store, name="hang"):
    path = store.events_dir / f"legacy-{name}-run" / name / "000003-complete.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}", encoding="utf-8")
    return path


def test_blocking_legacy_file_is_bounded_and_fails_closed_for_that_source(tmp_path, blocking):
    store, _ = _store(tmp_path)
    hang = _hang_file(store)
    reads = blocking(hang)
    identity = store.source_identity("logical://unrelated")

    started = time.monotonic()
    candidates = store._complete_events_for_source(identity)

    assert time.monotonic() - started < _BOUNDED_SECONDS
    assert candidates == {}
    assert store.find_current(identity) is None  # not complete -> fails closed to a re-mine
    assert reads.calls(hang) == 1  # the blocked file is never re-opened by later scans
    flagged = store.legacy_unreadable_sources[identity]
    assert flagged["status"] == _STATUS
    assert flagged["reason"] == "read-timeout"
    markers = list(store.events_dir.rglob(f"*-{_STATUS}.json"))
    assert len(markers) == 1
    marker = json.loads(markers[0].read_text(encoding="utf-8"))
    assert marker["status"] == _STATUS
    assert marker["source_identity"] == identity
    # The marker is a journal record, never mistaken for a COMPLETE event.
    assert not list(store.events_dir.rglob(f"*-{_STATUS}-complete.json"))


def test_blocked_legacy_file_does_not_stop_other_sources(tmp_path, blocking):
    store, run = _store(tmp_path)
    receipt = _complete(store, run, "logical://readable")
    identity, _ = _to_legacy_layout(store, "logical://readable")
    hang = _hang_file(store)
    blocking(hang)

    started = time.monotonic()
    current = store.find_current(identity)

    assert time.monotonic() - started < _BOUNDED_SECONDS
    assert current is not None
    assert current["receipt_id"] == receipt["receipt_id"]


def test_journal_marker_is_idempotent_across_scans_and_stores(tmp_path, blocking):
    store, _ = _store(tmp_path)
    hang = _hang_file(store)
    blocking(hang)
    identity = store.source_identity("logical://unrelated")

    store._complete_events_for_source(identity)
    store._complete_events_for_source(identity)
    ReceiptStore(store.palace_path)._complete_events_for_source(identity)

    assert len(list(store.events_dir.rglob(f"*-{_STATUS}.json"))) == 1


def test_blocked_reader_threads_are_bounded(tmp_path, blocking, monkeypatch):
    store, _ = _store(tmp_path)
    first = _hang_file(store, "a")
    second = _hang_file(store, "b")
    reads = blocking(first, second)
    monkeypatch.setattr(write_receipts_module, "_LEGACY_MAX_BLOCKED_READS", 1)
    identity = store.source_identity("logical://unrelated")

    started = time.monotonic()
    store._complete_events_for_source(identity)

    assert time.monotonic() - started < _BOUNDED_SECONDS
    assert reads.total() == 1  # the cap stops further reads; nothing else is opened
    assert store.legacy_unreadable_sources[identity]["status"] == _STATUS


def test_partitioned_coverage_skips_the_legacy_scan_entirely(tmp_path, blocking):
    store, run = _store(tmp_path)
    receipt = _complete(store, run, "logical://partitioned")
    hang = _hang_file(store)
    reads = blocking(hang)
    identity = store.source_identity("logical://partitioned")

    started = time.monotonic()
    current = store.find_current(identity)

    assert time.monotonic() - started < _TEST_TIMEOUT * 4  # no timeout was ever waited on
    assert current["receipt_id"] == receipt["receipt_id"]
    assert reads.calls(hang) == 0
    assert identity not in store.legacy_unreadable_sources
    assert not list(store.events_dir.rglob(f"*-{_STATUS}.json"))


def test_partition_with_a_legacy_predecessor_still_scans_legacy_events(tmp_path, blocking):
    store, run = _store(tmp_path)
    first = _complete(store, run, "logical://chain", b"one")
    second_run = store.create_run(caller="test-runner", mode="test", config={"fixture": 2})
    digest = sha256_bytes(b"two")
    session = store.begin_source(
        run=second_run,
        source_locator="logical://chain",
        source_content_hash=digest,
        source_version_hash=digest,
        source_size_bytes=3,
        adapter_name="fixture",
        adapter_version="1",
    )
    session.supersede(first, reason="source-changed")
    session.set_expected(drawers=0)
    second = session.complete(disposition="ZERO_OUTPUT")
    identity, paths = _event_path(store, "logical://chain")
    predecessor = next(p for p in paths if p.parent.name == first["receipt_id"])
    predecessor.unlink()  # the predecessor now lives only in the legacy layout (or is gone)
    hang = _hang_file(store)
    reads = blocking(hang)

    candidates = store._complete_events_for_source(identity)

    assert set(candidates) == {second["receipt_id"]}
    assert reads.calls(hang) == 1  # self-contained lineage was NOT proven, so the scan ran


def test_self_contained_partition_predicate():
    covered = write_receipts_module._partition_is_self_contained
    root = "00000000-0000-4000-8000-000000000001"
    child = "00000000-0000-4000-8000-000000000002"
    missing = "00000000-0000-4000-8000-000000000003"
    path = Path("x")
    assert covered({root: ({"relations": {}}, path)})
    assert covered(
        {
            root: ({"relations": {}}, path),
            child: ({"relations": {"predecessor_receipt_id": root}}, path),
        }
    )
    assert not covered({})
    assert not covered({child: ({"relations": {"predecessor_receipt_id": missing}}, path)})
    assert not covered({child: ({"relations": "malformed"}, path)})
    compat = {
        "predecessor_receipt_id": missing,
        "legacy_missing_predecessor_compatibility": (
            write_receipts_module.LEGACY_MISSING_PREDECESSOR_COMPATIBILITY
        ),
    }
    assert covered({child: ({"relations": compat}, path)})


def test_invalidation_reconstruction_is_bounded_by_the_same_timeout(tmp_path, blocking):
    store, _ = _store(tmp_path)
    hang = _hang_file(store)
    reads = blocking(hang)

    started = time.monotonic()
    records = store.invalidations_for("00000000-0000-4000-8000-0000000000aa")

    assert time.monotonic() - started < _BOUNDED_SECONDS
    assert records == []
    assert reads.calls(hang) == 1


def test_timeout_is_configurable_with_a_sane_default(monkeypatch):
    assert write_receipts_module._LEGACY_RECEIPT_READ_TIMEOUT_SECONDS == 10.0
    monkeypatch.setenv("MEMPALACE_LEGACY_RECEIPT_READ_TIMEOUT_SECONDS", "3")
    assert (
        write_receipts_module._read_positive_finite_timeout_from_env(
            "MEMPALACE_LEGACY_RECEIPT_READ_TIMEOUT_SECONDS", 10.0
        )
        == 3.0
    )


def test_remining_a_not_complete_source_is_a_safe_managed_rewrite(tmp_path):
    """The fail-closed outcome (no readable COMPLETE) must re-mine without loss or duplicates."""
    project = tmp_path / "project"
    project.mkdir()
    source = project / "remined.md"
    other = project / "untouched.md"
    text = "\n".join(f"remine detail {i} with enough context to chunk" for i in range(90))
    source.write_text(text, encoding="utf-8")
    other.write_text(text.replace("remine", "other"), encoding="utf-8")
    store, first_run = _store(tmp_path)
    collection = _MemoryCollection()
    kwargs = {
        "project_path": project,
        "collection": collection,
        "wing": "project",
        "rooms": [{"name": "general", "description": "general"}],
        "agent": "test-runner",
        "dry_run": False,
        "receipt_store": store,
    }
    process_file(filepath=source, receipt_run=first_run, **kwargs)
    process_file(filepath=other, receipt_run=first_run, **kwargs)
    ids_before = {
        name: sorted(collection.get(where={"source_file": str(path)})["ids"])
        for name, path in (("source", source), ("other", other))
    }
    docs_before = copy.deepcopy(collection.rows)
    assert ids_before["source"] and ids_before["other"]

    # Simulate the legacy receipt being unreadable: the source has drawers but no
    # readable COMPLETE and no index, so it is "not complete".
    identity = store.source_identity(str(source), local_path=True)
    for path in store.events_dir.rglob("*-complete.json"):
        event = json.loads(path.read_text(encoding="utf-8"))
        if event["source"]["identity"] == identity:
            path.unlink()
    (store.sources_dir / f"{write_receipts_module._digest_value(identity)}.json").unlink()
    assert store.find_current(identity) is None

    second_run = store.create_run(caller="test-runner", mode="test", config={"fixture": 1})
    drawers, _ = process_file(filepath=source, receipt_run=second_run, **kwargs)

    ids_after = {
        name: sorted(collection.get(where={"source_file": str(path)})["ids"])
        for name, path in (("source", source), ("other", other))
    }
    assert drawers == len(ids_before["source"])
    assert ids_after == ids_before  # deterministic drawer ids: nothing lost, nothing duplicated
    assert len(collection.rows) == len(docs_before)
    assert {k: v for k, v in collection.rows.items() if k in ids_before["other"]} == {
        k: v for k, v in docs_before.items() if k in ids_before["other"]
    }  # an unrelated source is untouched
    for item_id in ids_before["source"]:
        assert collection.rows[item_id][0] == docs_before[item_id][0]
    assert store.find_current(identity) is not None
    assert store._pending_recovery_paths(identity) == []  # the rewrite committed cleanly


def test_report_lines_name_each_flagged_source_count_and_no_paths(tmp_path, blocking):
    store, _ = _store(tmp_path)
    hang = _hang_file(store)
    blocking(hang)
    assert legacy_unreadable_report_lines(store) == []

    store._complete_events_for_source(store.source_identity("logical://one"))
    store._complete_events_for_source(store.source_identity("logical://two"))
    lines = legacy_unreadable_report_lines(store)

    text = "\n".join(lines)
    assert _STATUS in text
    assert "2 source(s)" in text
    assert str(tmp_path) not in text


def _partition_hang_file(store, identity):
    digest = write_receipts_module._digest_value(identity)
    path = store.events_dir / digest / "run-id" / "receipt-id" / "000003-complete.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}", encoding="utf-8")
    return path


def test_blocking_file_under_another_sources_partition_is_never_opened(tmp_path, blocking):
    store, _ = _store(tmp_path)
    owner = store.source_identity("logical://owner")
    other = store.source_identity("logical://other")
    hang = _partition_hang_file(store, owner)
    reads = blocking(hang)

    started = time.monotonic()
    candidates = store._complete_events_for_source(other)

    assert time.monotonic() - started < _TEST_TIMEOUT * 4  # no timeout was waited on
    assert candidates == {}
    assert reads.calls(hang) == 0  # the open was never attempted
    assert other not in store.legacy_unreadable_sources
    assert not list(store.events_dir.rglob(f"*-{_STATUS}.json"))


def test_blocking_file_under_the_sources_own_partition_fails_closed_for_it_only(tmp_path, blocking):
    store, _ = _store(tmp_path)
    owner = store.source_identity("logical://owner")
    other = store.source_identity("logical://other")
    hang = _partition_hang_file(store, owner)
    reads = blocking(hang)

    started = time.monotonic()
    assert store._complete_events_for_source(owner) == {}
    assert store.find_current(owner) is None
    assert store._complete_events_for_source(other) == {}

    assert time.monotonic() - started < _BOUNDED_SECONDS
    assert reads.calls(hang) == 1  # waited once, never re-opened
    assert store.legacy_unreadable_sources[owner]["status"] == _STATUS
    assert other not in store.legacy_unreadable_sources


def test_genuine_legacy_file_outside_any_partition_still_gets_the_bounded_read(tmp_path, blocking):
    store, _ = _store(tmp_path)
    other = store.source_identity("logical://other")
    hang = _hang_file(store)
    reads = blocking(hang)

    store._complete_events_for_source(other)

    assert reads.calls(hang) == 1
    assert store.legacy_unreadable_sources[other]["status"] == _STATUS


def test_foreign_partition_check_is_exact():
    check = write_receipts_module._is_foreign_partition_path
    events = Path("events")
    own = "a" * 64
    other = "b" * 64
    assert check(events / other / "r" / "c" / "1-complete.json", events, own)
    assert not check(events / own / "r" / "c" / "1-complete.json", events, own)
    assert not check(events / "legacy-run" / "c" / "1-complete.json", events, own)
    assert not check(events / ("B" * 64) / "c" / "1-complete.json", events, own)
    assert not check(events / ("b" * 63) / "c" / "1-complete.json", events, own)
    assert not check(Path("elsewhere") / other / "1-complete.json", events, own)
