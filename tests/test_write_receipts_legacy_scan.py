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
from test_write_receipts import (
    _begin_recovery_rewrite,
    _managed_write_scope,
    _seed_receipted_recovery_source,
)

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


def _assert_unreadable(store, identity):
    """Write-path lookup raises; the reporting lookup returns None for the same state."""
    with pytest.raises(write_receipts_module.LegacyReceiptUnreadableError):
        store.find_current(identity)
    assert store.find_current_read_only(identity) is None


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
    candidates, incomplete = store._scan_complete_events(identity)

    assert time.monotonic() - started < _BOUNDED_SECONDS
    assert candidates == {}
    assert incomplete
    _assert_unreadable(store, identity)  # not complete -> fails closed to a re-mine
    assert reads.calls(hang) == 1  # the blocked file is never re-opened by later scans
    flagged = store.legacy_unreadable_sources[identity]
    assert flagged["status"] == _STATUS
    assert flagged["reason"] == "read-timeout"
    assert flagged["source_identity"] == identity
    # The flag is kept in memory only: no diagnostic write on the journal whose read
    # just timed out (that write could block too), and nothing that reads as COMPLETE.
    assert not list(store.events_dir.rglob(f"*-{_STATUS}.json"))
    assert not list(store.events_dir.rglob(f"*-{_STATUS}-complete.json"))


def test_unreadable_legacy_file_makes_a_source_not_complete_not_complete_from_a_partial_set(
    tmp_path, blocking
):
    store, run = _store(tmp_path)
    _complete(store, run, "logical://readable")
    identity, _ = _to_legacy_layout(store, "logical://readable")
    hang = _hang_file(store)
    blocking(hang)
    index = store.sources_dir / f"{write_receipts_module._digest_value(identity)}.json"
    before = index.read_bytes()

    started = time.monotonic()
    current = store.find_current_read_only(identity)

    assert time.monotonic() - started < _BOUNDED_SECONDS
    assert current is None  # an unreadable legacy file leaves the source unproven: not complete
    assert index.read_bytes() == before  # and the index is never repaired from a partial set


def test_timeout_flag_never_writes_to_the_journal_across_scans_and_stores(
    tmp_path, blocking, monkeypatch
):
    store, _ = _store(tmp_path)
    hang = _hang_file(store)
    blocking(hang)
    identity = store.source_identity("logical://unrelated")
    writes = []
    real_write = write_receipts_module._atomic_write_json

    def record_write(path, *args, **kwargs):
        writes.append(Path(path))
        return real_write(path, *args, **kwargs)

    monkeypatch.setattr(write_receipts_module, "_atomic_write_json", record_write)

    store._scan_complete_events(identity)
    store._scan_complete_events(identity)
    reopened = ReceiptStore(store.palace_path)
    reopened._scan_complete_events(identity)
    assert reopened.find_current_read_only(identity) is None

    assert writes == []  # the timeout path performs no filesystem write at all
    assert not list(store.events_dir.rglob(f"*-{_STATUS}.json"))
    assert store.legacy_unreadable_sources[identity]["status"] == _STATUS
    assert reopened.legacy_unreadable_sources[identity]["status"] == _STATUS


def test_blocked_reader_threads_are_bounded(tmp_path, blocking, monkeypatch):
    store, _ = _store(tmp_path)
    first = _hang_file(store, "a")
    second = _hang_file(store, "b")
    reads = blocking(first, second)
    monkeypatch.setattr(write_receipts_module, "_LEGACY_MAX_INFLIGHT_READS", 1)
    identity = store.source_identity("logical://unrelated")

    started = time.monotonic()
    store._scan_complete_events(identity)

    assert time.monotonic() - started < _BOUNDED_SECONDS
    assert reads.total() == 1  # the cap stops further reads; nothing else is opened
    assert store.legacy_unreadable_sources[identity]["status"] == _STATUS


def test_invalidation_reconstruction_is_bounded_by_the_same_timeout(tmp_path, blocking):
    store, _ = _store(tmp_path)
    hang = _hang_file(store)
    reads = blocking(hang)

    started = time.monotonic()
    with pytest.raises(write_receipts_module.LegacyReceiptUnreadableError):
        store.invalidations_for("00000000-0000-4000-8000-0000000000aa")  # never "none"

    assert time.monotonic() - started < _BOUNDED_SECONDS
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

    store._scan_complete_events(store.source_identity("logical://one"))
    store._scan_complete_events(store.source_identity("logical://two"))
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
    candidates, incomplete = store._scan_complete_events(other)

    assert time.monotonic() - started < _TEST_TIMEOUT * 4  # no timeout was waited on
    assert candidates == {}
    assert not incomplete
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
    assert store._scan_complete_events(owner) == ({}, True)
    _assert_unreadable(store, owner)
    assert store._scan_complete_events(other) == ({}, False)

    assert time.monotonic() - started < _BOUNDED_SECONDS
    assert reads.calls(hang) == 1  # waited once, never re-opened
    assert store.legacy_unreadable_sources[owner]["status"] == _STATUS
    assert other not in store.legacy_unreadable_sources


def test_genuine_legacy_file_outside_any_partition_still_gets_the_bounded_read(tmp_path, blocking):
    store, _ = _store(tmp_path)
    other = store.source_identity("logical://other")
    hang = _hang_file(store)
    reads = blocking(hang)

    store._scan_complete_events(other)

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


def _two_receipts(store, locator):
    first_run = store.create_run(caller="test-runner", mode="test", config={"fixture": 1})
    first = _complete(store, first_run, locator, b"one")
    second_run = store.create_run(caller="test-runner", mode="test", config={"fixture": 2})
    digest = sha256_bytes(b"two")
    session = store.begin_source(
        run=second_run,
        source_locator=locator,
        source_content_hash=digest,
        source_version_hash=digest,
        source_size_bytes=3,
        adapter_name="fixture",
        adapter_version="1",
    )
    session.supersede(first, reason="source-changed")
    session.set_expected(drawers=0)
    return first, session.complete(disposition="ZERO_OUTPUT")


def test_older_readable_receipt_never_wins_while_its_successor_is_blocked(tmp_path, blocking):
    store, _ = _store(tmp_path)
    first, second = _two_receipts(store, "logical://chain")
    identity, paths = _event_path(store, "logical://chain")
    successor = next(p for p in paths if p.parent.name == second["receipt_id"])
    index = store.sources_dir / f"{write_receipts_module._digest_value(identity)}.json"
    reads = blocking(successor)

    started = time.monotonic()
    current = store.find_current_read_only(identity)  # index points at the blocked successor
    again = store.find_current_read_only(identity)
    _assert_unreadable(store, identity)  # the write-path lookup raises instead

    assert time.monotonic() - started < _BOUNDED_SECONDS
    assert current is None and again is None  # never the older readable first receipt
    assert reads.calls(successor) == 1  # the indexed read uses the shared in-flight cache
    assert store.legacy_unreadable_sources[identity]["status"] == _STATUS
    assert first["receipt_id"] != second["receipt_id"]

    index.unlink()  # no index: the scan itself must not resolve/repair from a partial set
    _assert_unreadable(store, identity)
    assert not index.exists()


def test_one_admission_limit_bounds_readers_across_entry_points(tmp_path, blocking, monkeypatch):
    store, run = _store(tmp_path)
    _complete(store, run, "logical://indexed")
    identity, indexed_target = _to_legacy_layout(store, "logical://indexed")
    legacy = _hang_file(store, "a")
    reads = blocking(legacy, indexed_target)
    monkeypatch.setattr(write_receipts_module, "_LEGACY_MAX_INFLIGHT_READS", 1)

    with pytest.raises(write_receipts_module.LegacyReceiptUnreadableError):
        store.invalidations_for("00000000-0000-4000-8000-0000000000aa")
    first_calls = reads.total()
    assert first_calls == 1  # one reader admitted; it is still blocked and holds the slot
    assert len(store._inflight_reads) == 1

    _assert_unreadable(store, identity)  # indexed entry point: refused, not started
    assert store._scan_complete_events(store.source_identity("logical://x"))[1]
    assert reads.total() == first_calls  # no entry point started another reader
    assert len(store._inflight_reads) == 1

    reads.release.set()
    deadline = time.monotonic() + _BOUNDED_SECONDS
    while store._inflight_reads and time.monotonic() < deadline:
        time.sleep(0.01)
    assert store._inflight_reads == {}  # the slot was released only when the reader exited


def test_concurrent_requests_for_one_path_share_one_reader(tmp_path, blocking):
    store, _ = _store(tmp_path)
    hang = _hang_file(store)
    reads = blocking(hang)
    outcomes = []

    def request():
        try:
            store._read_bounded(hang)
        except write_receipts_module._LegacyReadTimeout:
            outcomes.append("timeout")

    threads = [threading.Thread(target=request) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(_BOUNDED_SECONDS)

    assert outcomes == ["timeout"] * 4
    assert reads.calls(hang) == 1  # deduplicated: one reader, many waiters


def test_remine_with_a_real_timeout_and_the_blocked_receipt_present_never_duplicates(
    tmp_path, blocking
):
    project = tmp_path / "project"
    project.mkdir()
    source = project / "blocked.md"
    source.write_text(
        "\n".join(f"blocked detail {i} with enough context to chunk" for i in range(90)),
        encoding="utf-8",
    )
    store, first_run = _store(tmp_path)
    collection = _MemoryCollection()
    kwargs = {
        "filepath": source,
        "project_path": project,
        "collection": collection,
        "wing": "project",
        "rooms": [{"name": "general", "description": "general"}],
        "agent": "test-runner",
        "dry_run": False,
        "receipt_store": store,
    }
    process_file(receipt_run=first_run, **kwargs)
    ids_before = sorted(collection.rows)
    docs_before = copy.deepcopy(collection.rows)
    identity = store.source_identity(str(source), local_path=True)
    (blocked_path,) = _event_path_for_identity(store, identity)
    reads = blocking(blocked_path)

    second_run = store.create_run(caller="test-runner", mode="test", config={"fixture": 1})
    started = time.monotonic()
    with pytest.raises(write_receipts_module.LegacyReceiptUnreadableError):
        process_file(receipt_run=second_run, **kwargs)

    assert time.monotonic() - started < _BOUNDED_SECONDS * 3
    assert reads.calls(blocked_path) == 1
    assert sorted(collection.rows) == ids_before  # no duplicates, nothing lost
    assert {k: v[0] for k, v in collection.rows.items()} == {
        k: v[0] for k, v in docs_before.items()
    }
    assert store.legacy_unreadable_sources[identity]["status"] == _STATUS


def _event_path_for_identity(store, identity):
    digest = write_receipts_module._digest_value(identity)
    return sorted((store.events_dir / digest).rglob("*-complete.json"))


# --- the partition never proves the legacy layout is empty -------------------------------


def _open_session(store, locator, tag, supersede=None):
    run = store.create_run(caller="test-runner", mode="test", config={"fixture": tag})
    digest = sha256_bytes(f"content-{tag}".encode())
    session = store.begin_source(
        run=run,
        source_locator=locator,
        source_content_hash=digest,
        source_version_hash=digest,
        source_size_bytes=3,
        adapter_name="fixture",
        adapter_version="1",
    )
    if supersede is not None:
        session.supersede(supersede, reason="source-changed")
    session.set_expected(drawers=0)
    return session


def _move_to_legacy(store, identity, receipt_id):
    (path,) = [p for p in _event_path_for_identity(store, identity) if p.parent.name == receipt_id]
    target = store.events_dir / "legacy-run" / path.parent.name / path.name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(path), str(target))
    return target


def _point_index_at(store, identity, receipt):
    (path,) = [
        p
        for p in _event_path_for_identity(store, identity)
        if p.parent.name == receipt["receipt_id"]
    ]
    store.set_current(receipt, path)


def test_legacy_second_head_outside_the_partition_is_never_hidden(tmp_path):
    store, _ = _store(tmp_path)
    locator = "logical://two-heads"
    first_session = _open_session(store, locator, 1)
    second_session = _open_session(store, locator, 2)  # a second rootless head
    first = first_session.complete(disposition="ZERO_OUTPUT")
    second = second_session.complete(disposition="ZERO_OUTPUT")
    identity = store.source_identity(locator)
    _move_to_legacy(store, identity, second["receipt_id"])  # legacy head, outside the partition
    _point_index_at(store, identity, first)  # the index points inside the partition

    with pytest.raises(write_receipts_module.ReceiptConflictError):
        store.find_current(identity)
    with pytest.raises(write_receipts_module.ReceiptConflictError):
        store.find_current_read_only(identity)


def test_unindexed_legacy_competing_successor_is_never_hidden(tmp_path):
    store, _ = _store(tmp_path)
    locator = "logical://fork"
    root = _open_session(store, locator, 1).complete(disposition="ZERO_OUTPUT")
    in_partition = _open_session(store, locator, 2, supersede=root)
    competing = _open_session(store, locator, 3, supersede=root)
    kept = in_partition.complete(disposition="ZERO_OUTPUT")
    legacy = competing.complete(disposition="ZERO_OUTPUT")
    identity = store.source_identity(locator)
    _move_to_legacy(store, identity, legacy["receipt_id"])
    _point_index_at(store, identity, kept)  # no set_current ever reached the legacy successor

    with pytest.raises(write_receipts_module.ReceiptConflictError):
        store.find_current(identity)


def test_unindexed_legacy_successor_of_the_indexed_head_is_not_skipped(tmp_path):
    store, _ = _store(tmp_path)
    locator = "logical://successor"
    root = _open_session(store, locator, 1).complete(disposition="ZERO_OUTPUT")
    successor = _open_session(store, locator, 2, supersede=root).complete(disposition="ZERO_OUTPUT")
    identity = store.source_identity(locator)
    _move_to_legacy(store, identity, successor["receipt_id"])
    _point_index_at(store, identity, root)

    assert store.find_current_read_only(identity)["receipt_id"] == successor["receipt_id"]


def test_unreadable_file_outside_the_partition_fails_closed_even_for_a_clean_partition(
    tmp_path, blocking
):
    store, run = _store(tmp_path)
    _complete(store, run, "logical://clean")
    identity = store.source_identity("logical://clean")
    hang = _hang_file(store)
    reads = blocking(hang)

    _assert_unreadable(store, identity)  # never COMPLETE: the file could be a head
    assert reads.calls(hang) == 1
    assert store.legacy_unreadable_sources[identity]["status"] == _STATUS


def test_the_scan_stops_after_the_first_timeout_once_incomplete(tmp_path, blocking):
    store, _ = _store(tmp_path)
    first = _hang_file(store, "a")
    second = _hang_file(store, "b")
    third = _hang_file(store, "c")
    reads = blocking(first, second, third)
    identity = store.source_identity("logical://nothing")

    started = time.monotonic()
    candidates, incomplete = store._scan_complete_events(identity)

    assert incomplete and candidates == {}
    assert time.monotonic() - started < _TEST_TIMEOUT * 4  # one wait, not one per file
    assert reads.total() == 1
    assert len(store._inflight_reads) == 1


def test_a_reader_that_cannot_start_leaves_no_slot_behind(tmp_path, monkeypatch):
    store, _ = _store(tmp_path)
    path = _hang_file(store)

    def refuse(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", refuse)
    with pytest.raises(write_receipts_module._LegacyReadTimeout):
        store._read_bounded(path)

    assert store._inflight_reads == {}  # failing closed, but the admission slot is not leaked
    monkeypatch.undo()
    assert store._read_bounded(path) == {}


def _rewrite_with_blocked_complete(tmp_path, blocking):
    palace, store, collection, locator, baseline, snapshot = _seed_receipted_recovery_source(
        tmp_path
    )
    rewrite, recovery_path = _begin_recovery_rewrite(store, locator, baseline, snapshot)
    collection.delete(ids=list(snapshot.ids))
    rewrite.set_expected(drawers=0)
    rewrite.complete()
    reopened = ReceiptStore(palace)
    identity = baseline["source"]["identity"]
    (blocked,) = [
        p
        for p in reopened.events_dir.rglob("*-complete.json")
        if p.parent.name == rewrite.receipt_id
    ]
    return reopened, collection, identity, rewrite, recovery_path, blocking(blocked)


def test_reconcile_leaves_the_recovery_pending_when_the_journal_is_unreadable(tmp_path, blocking):
    reopened, collection, identity, rewrite, recovery_path, reads = _rewrite_with_blocked_complete(
        tmp_path, blocking
    )

    with _managed_write_scope(reopened):
        outcomes = reopened.reconcile_pending_rewrites({"drawers": collection})

    assert outcomes == ()  # neither commit nor restore can be proven
    assert recovery_path.exists()
    assert reopened.legacy_unreadable_sources[identity]["status"] == _STATUS
    assert reads.total() == 1  # the shared in-flight reader is reused, not restarted


def test_finalize_raises_and_keeps_the_recovery_when_the_journal_is_unreadable(tmp_path, blocking):
    reopened, collection, identity, rewrite, recovery_path, _ = _rewrite_with_blocked_complete(
        tmp_path, blocking
    )

    with _managed_write_scope(reopened):
        with pytest.raises(write_receipts_module.LegacyReceiptUnreadableError):
            reopened.finalize_rewrite_recovery(
                identity, rewrite.receipt_id, collections={"drawers": collection}
            )
    assert recovery_path.exists()


def _journal_events(store):
    return sorted(
        p.relative_to(store.events_dir).as_posix()
        for p in store.events_dir.rglob("*.json")
        if "legacy-unreadable" not in p.parts
    )


def test_begin_source_refuses_an_unreadable_head_instead_of_starting_a_fresh_write(
    tmp_path, blocking
):
    palace, store, collection, locator, baseline, _ = _seed_receipted_recovery_source(tmp_path)
    reopened = ReceiptStore(palace)
    identity = baseline["source"]["identity"]
    (head,) = [
        p
        for p in reopened.events_dir.rglob("*-complete.json")
        if p.parent.name == baseline["receipt_id"]
    ]
    reads = blocking(head)  # the indexed head cannot be read; no recovery is pending
    events_before = _journal_events(reopened)
    rows_before = copy.deepcopy(collection.rows)
    run = reopened.create_run(caller="test-runner", mode="test", config={"fixture": 9})
    digest = sha256_bytes(b"fresh write")

    with pytest.raises(write_receipts_module.LegacyReceiptUnreadableError):
        reopened.begin_source(
            run=run,
            source_locator=locator,
            source_content_hash=digest,
            source_version_hash=digest,
            source_size_bytes=11,
            adapter_name="recovery-fixture",
            adapter_version="1",
        )

    assert reopened.legacy_unreadable_sources[identity]["status"] == _STATUS
    assert reads.total() == 1
    assert _journal_events(reopened) == events_before  # no START, no COMPLETE
    assert collection.rows == rows_before


def test_reconcile_never_restores_when_the_second_head_lookup_is_unreadable(tmp_path, blocking):
    palace, store, collection, locator, baseline, snapshot = _seed_receipted_recovery_source(
        tmp_path
    )
    _, recovery_path = _begin_recovery_rewrite(store, locator, baseline, snapshot)
    reopened = ReceiptStore(palace)
    (head,) = [
        p
        for p in reopened.events_dir.rglob("*-complete.json")
        if p.parent.name == baseline["receipt_id"]
    ]
    reads = blocking()
    guarded = write_receipts_module._read_json
    seen = {"count": 0}

    def block_from_the_second_read(path):
        if Path(path) == head:
            seen["count"] += 1
            if seen["count"] == 2:  # the journal scan read it fine; the index lookup blocks
                reads.blocked.add(head)
                reads.attempts[head] = 0
        return guarded(path)

    write_receipts_module._read_json = block_from_the_second_read
    try:
        events_before = _journal_events(reopened)
        rows_before = copy.deepcopy(collection.rows)
        with _managed_write_scope(reopened):
            outcomes = reopened.reconcile_pending_rewrites({"drawers": collection})
    finally:
        write_receipts_module._read_json = guarded

    assert outcomes == ()  # restore was never chosen
    assert recovery_path.exists()
    assert baseline["source"]["identity"] in reopened.legacy_unreadable_sources
    assert _journal_events(reopened) == events_before
    assert collection.rows == rows_before


def test_a_later_lookup_that_times_out_before_the_purge_never_reads_as_absent(tmp_path, blocking):
    project = tmp_path / "project"
    project.mkdir()
    source = project / "later.md"
    source.write_text(
        "\n".join(f"later detail {i} with enough context to chunk" for i in range(90)),
        encoding="utf-8",
    )
    store, first_run = _store(tmp_path)
    collection = _MemoryCollection()
    kwargs = {
        "filepath": source,
        "project_path": project,
        "collection": collection,
        "wing": "project",
        "rooms": [{"name": "general", "description": "general"}],
        "agent": "test-runner",
        "dry_run": False,
        "receipt_store": store,
    }
    process_file(receipt_run=first_run, **kwargs)
    rows_before = copy.deepcopy(collection.rows)
    identity = store.source_identity(str(source), local_path=True)
    (head,) = _event_path_for_identity(store, identity)
    completes_before = _journal_events(store)
    reads = blocking()
    guarded = write_receipts_module._read_json
    seen = {"count": 0}

    def block_after_begin_source(path):
        if Path(path) == head:
            seen["count"] += 1
            if seen["count"] == 3:  # begin_source's lookup read it twice (index + scan)
                reads.blocked.add(head)
                reads.attempts[head] = 0
        return guarded(path)

    write_receipts_module._read_json = block_after_begin_source
    try:
        second_run = store.create_run(caller="test-runner", mode="test", config={"fixture": 1})
        with pytest.raises(write_receipts_module.LegacyReceiptUnreadableError):
            process_file(receipt_run=second_run, **kwargs)
    finally:
        write_receipts_module._read_json = guarded

    assert seen["count"] >= 3  # the first lookup succeeded; a later one is the one that blocked
    assert reads.calls(head) == 1
    assert [e for e in _journal_events(store) if e.endswith("-complete.json")] == [
        e for e in completes_before if e.endswith("-complete.json")
    ]  # no new COMPLETE
    assert collection.rows == rows_before  # nothing purged or republished
