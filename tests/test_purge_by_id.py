"""The managed purge deletes by id after an in-Python content check, never by document filter.

A ``where_document`` condition is evaluated by scanning every document in the collection
(about 88 MB read per delete at 100k documents), whatever ``ids`` says. The purge instead
reads the candidate row by id under the exclusive write lock, compares it with the
validated snapshot in Python, and deletes only that id.
"""

import copy
import json

import pytest
from test_write_receipts import (
    _begin_recovery_rewrite,
    _managed_write_scope,
    _MemoryCollection,
    _seed_receipted_recovery_source,
    _long_source_text,
    _store_and_run,
)

import mempalace.write_receipts as write_receipts_module
from mempalace.miner import process_file
from mempalace.write_receipts import (
    META_OUTPUT_CONTENT_HASH,
    ReceiptRecoveryError,
    purge_managed_source_snapshot,
    sha256_bytes,
    snapshot_managed_source_rows,
    stamp_output_metadata,
)


class _RecordingCollection(_MemoryCollection):
    """An in-memory collection that remembers the arguments of every delete."""

    def __init__(self):
        super().__init__()
        self.delete_arguments = []

    def delete(self, *, ids=None, where=None, where_document=None):
        self.delete_arguments.append({"ids": ids, "where": where, "where_document": where_document})
        return super().delete(ids=ids, where=where, where_document=where_document)


def _recording_copy(collection):
    recording = _RecordingCollection()
    recording.rows = {
        item_id: (doc, dict(meta)) for item_id, (doc, meta) in collection.rows.items()
    }
    return recording


_VERSION_FIELDS = {"chunk_index": 0, "filed_at": "2026-01-01T00:00:00"}


def _legacy_source(tmp_path, hash_state):
    """A receipted source whose baseline row is unstamped ("legacy") or has a stale hash.

    ``legacy`` rows keep the miner's version fields (chunk index and write timestamp) but
    no content hash. ``bare`` rows have neither, so the store cannot verify them.
    """
    _, store, seeded, source_locator, baseline, _ = _seed_receipted_recovery_source(tmp_path)
    collection = _recording_copy(seeded)
    document, metadata = collection.rows["baseline-row"]
    metadata = dict(metadata)
    if hash_state == "legacy":
        metadata.pop(META_OUTPUT_CONTENT_HASH)
        metadata.update(_VERSION_FIELDS)
    elif hash_state == "bare":
        metadata.pop(META_OUTPUT_CONTENT_HASH)
    else:
        metadata[META_OUTPUT_CONTENT_HASH] = sha256_bytes(b"a different document")
    collection.rows["baseline-row"] = (document, metadata)
    # Rows of other sources, one of them shaped like a regex over the baseline text.
    collection.rows["bystander-text"] = (
        f"(?s)^{document}$",
        {"source_file": "logical://other/source"},
    )
    collection.rows["bystander-plain"] = ("unrelated text", {"source_file": "logical://other/two"})
    snapshot = snapshot_managed_source_rows(
        collection,
        source_file=source_locator,
        source_identity=baseline["source"]["identity"],
        local_path=False,
    )
    _, recovery_path = _begin_recovery_rewrite(store, source_locator, baseline, snapshot)
    return store, collection, source_locator, baseline, snapshot, recovery_path


def _purge(store, collection, source_locator, baseline, snapshot, recovery_path):
    with _managed_write_scope(store):
        return purge_managed_source_snapshot(
            collection,
            snapshot,
            recovery_path=recovery_path,
            collection_name="drawers",
            source_file=source_locator,
            source_identity=baseline["source"]["identity"],
            local_path=False,
        )


@pytest.mark.parametrize("hash_state", ["legacy", "stale"])
def test_purge_removes_exactly_the_matching_ids_and_sends_no_document_filter(tmp_path, hash_state):
    store, collection, source_locator, baseline, snapshot, recovery_path = _legacy_source(
        tmp_path, hash_state
    )

    deleted = _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert deleted == ["baseline-row"]
    assert sorted(collection.rows) == ["bystander-plain", "bystander-text"]
    assert [call["ids"] for call in collection.delete_arguments] == [["baseline-row"]]
    assert all(call["where_document"] is None for call in collection.delete_arguments)


@pytest.mark.parametrize("hash_state", ["legacy", "stale"])
def test_changed_content_is_refused_before_any_delete(tmp_path, hash_state):
    store, collection, source_locator, baseline, snapshot, recovery_path = _legacy_source(
        tmp_path, hash_state
    )
    document, metadata = collection.rows["baseline-row"]
    collection.rows["baseline-row"] = (document + " edited by someone else", metadata)
    before = {item_id: row for item_id, row in collection.rows.items()}

    with pytest.raises(ReceiptRecoveryError):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert collection.delete_arguments == []
    assert collection.rows == before  # the edited row, and the bystanders, are all still there
    assert recovery_path.exists()


def test_content_changed_between_validation_and_delete_is_not_deleted(tmp_path, monkeypatch):
    store, collection, source_locator, baseline, snapshot, recovery_path = _legacy_source(
        tmp_path, "legacy"
    )
    original_delete_rows = write_receipts_module._purge_validated_rows
    swapped = []

    def swap_content_then_delete(*args, **kwargs):
        # Validation is done; a direct writer now changes the row before the per-row read.
        swapped.append(True)
        _document, metadata = collection.rows["baseline-row"]
        collection.rows["baseline-row"] = ("replaced by a direct writer", metadata)
        return original_delete_rows(*args, **kwargs)

    monkeypatch.setattr(write_receipts_module, "_purge_validated_rows", swap_content_then_delete)

    with pytest.raises(ReceiptRecoveryError, match="changed before conditional deletion"):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert swapped == [True]
    assert collection.delete_arguments == []  # refused on the in-Python compare, no delete sent
    assert collection.rows["baseline-row"][0] == "replaced by a direct writer"
    assert len(collection.rows) == 3  # count unchanged
    assert recovery_path.exists()


def test_another_rows_regex_shaped_content_is_never_deleted(tmp_path):
    store, collection, source_locator, baseline, snapshot, recovery_path = _legacy_source(
        tmp_path, "legacy"
    )
    bystander_before = collection.rows["bystander-text"]

    _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert collection.rows["bystander-text"] == bystander_before
    assert collection.count() == 2


def test_delete_helper_refuses_a_document_filter(tmp_path):
    _, _, collection, _, _, _ = _seed_receipted_recovery_source(tmp_path)

    with pytest.raises(ReceiptRecoveryError, match="must not send a document filter"):
        write_receipts_module._delete_collection_row_by_id(
            collection,
            {"ids": ["baseline-row"], "where_document": {"$regex": "x"}},
        )

    assert collection.delete_calls == 0


def _multi_row_source(tmp_path, count=3):
    """A receipted source with ``count`` content-hashed baseline rows (a verified purge)."""
    palace, store, run = _store_and_run(tmp_path)
    collection = _RecordingCollection()
    source_locator = "logical://recovery/multi"
    source_hash = sha256_bytes(b"multi baseline")
    session = store.begin_source(
        run=run,
        source_locator=source_locator,
        source_content_hash=source_hash,
        source_version_hash=source_hash,
        source_size_bytes=14,
        adapter_name="recovery-fixture",
        adapter_version="1",
    )
    for index in range(count):
        document = f"durable baseline row {index}"
        metadata = stamp_output_metadata(
            {"source_file": source_locator, "chunk_index": index}, session, document
        )
        collection.upsert(documents=[document], ids=[f"row-{index}"], metadatas=[metadata])
        session.record_output(f"row-{index}", document)
    session.set_expected(drawers=count)
    baseline = session.complete()
    snapshot = snapshot_managed_source_rows(
        collection,
        source_file=source_locator,
        source_identity=baseline["source"]["identity"],
        local_path=False,
    )
    _, recovery_path = _begin_recovery_rewrite(store, source_locator, baseline, snapshot)
    return store, collection, source_locator, baseline, snapshot, recovery_path


def test_row_changed_at_the_storage_boundary_is_not_deleted(tmp_path):
    """The row changes after the last read, inside the delete call, so only the store can refuse."""
    store, collection, source_locator, baseline, snapshot, recovery_path = _legacy_source(
        tmp_path, "legacy"
    )
    real_delete = collection.delete
    swapped = []

    def swap_version_then_delete(*, ids=None, where=None, where_document=None):
        # A direct writer upserts a new version of the row between our read and the delete.
        document, metadata = collection.rows["baseline-row"]
        collection.rows["baseline-row"] = (
            "rewritten by a direct writer",
            {**metadata, "filed_at": "2027-01-01T00:00:00"},
        )
        swapped.append(where)
        return real_delete(ids=ids, where=where, where_document=where_document)

    collection.delete = swap_version_then_delete

    with pytest.raises(ReceiptRecoveryError, match="did not remove the validated row"):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert len(swapped) == 1
    pinned = swapped[0]["$and"]
    assert {"chunk_index": 0} in pinned
    assert {"filed_at": _VERSION_FIELDS["filed_at"]} in pinned
    assert {"source_file": source_locator} in pinned
    assert collection.rows["baseline-row"][0] == "rewritten by a direct writer"
    assert recovery_path.exists()


def test_bare_legacy_row_is_held_skipped_and_the_purge_goes_on(tmp_path):
    store, collection, source_locator, baseline, snapshot, recovery_path = _legacy_source(
        tmp_path, "bare"
    )
    before = copy.deepcopy(collection.rows)

    deleted = _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert deleted == []  # nothing verifiable to delete, and no failure for the source
    assert collection.delete_arguments == []
    assert collection.rows == before  # the legacy row is untouched
    hold = recovery_path.with_name(recovery_path.name + ".hold")
    entry = json.loads(hold.read_text(encoding="utf-8"))
    assert [h["item_ids"] for h in entry["holds"]] == [["baseline-row"]]
    assert "durable baseline row" not in hold.read_text(encoding="utf-8")
    assert recovery_path.exists()


def test_source_with_a_held_legacy_row_still_writes_its_new_chunks(tmp_path):
    """The real palace has many unstamped legacy rows; they must not fail the whole source."""
    project = tmp_path / "project"
    project.mkdir()
    source = project / "mixed.md"
    source.write_text(_long_source_text("first"), encoding="utf-8")
    _, store, first_run = _store_and_run(tmp_path, config={"pipeline": "same"})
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
    assert collection.rows
    collection.rows["unstamped-legacy"] = (
        "legacy text without any version metadata",
        {"source_file": str(source), "wing": "project", "room": "general"},
    )

    source.write_text(_long_source_text("second"), encoding="utf-8")
    second_run = store.create_run(caller="test-runner", mode="test", config={"pipeline": "same"})
    drawers, _ = process_file(receipt_run=second_run, **kwargs)

    assert drawers > 0
    assert "unstamped-legacy" in collection.rows  # held, not deleted
    # Chunk ids are positional, so judge replacement by content, not by id.
    documents = [
        doc for item_id, (doc, _) in collection.rows.items() if item_id != "unstamped-legacy"
    ]
    assert documents  # the new chunks are there
    assert all("second" in doc and "first" not in doc for doc in documents)
    holds = list(store.recoveries_dir.glob("*/*.hold"))
    assert len(holds) == 1
    entry = json.loads(holds[0].read_text(encoding="utf-8"))
    assert [h["item_ids"] for h in entry["holds"]] == [["unstamped-legacy"]]


def _fail_after_first_delete(collection):
    real_delete = collection.delete
    state = {"calls": 0}

    def delete(*, ids=None, where=None, where_document=None):
        state["calls"] += 1
        if state["calls"] == 2:
            raise RuntimeError("store went away during the second delete")
        return real_delete(ids=ids, where=where, where_document=where_document)

    collection.delete = delete
    return state


def test_failure_after_first_delete_restores_every_row_and_reads_it_back(tmp_path):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    before = copy.deepcopy(collection.rows)
    state = _fail_after_first_delete(collection)

    with pytest.raises(RuntimeError, match="second delete"):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert state["calls"] == 2  # the first delete really happened before the failure
    assert collection.rows == before
    assert recovery_path.exists()
    assert not recovery_path.with_name(recovery_path.name + ".hold").exists()


def test_failed_restore_reports_restore_failed_and_writes_a_hold(tmp_path):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    _fail_after_first_delete(collection)

    def broken_add(**kwargs):
        raise RuntimeError("store refuses writes")

    collection.add = broken_add

    with pytest.raises(ReceiptRecoveryError, match="restore-failed"):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert "row-0" not in collection.rows  # the first row stays deleted: nothing hid that
    hold = recovery_path.with_name(recovery_path.name + ".hold")
    entry = json.loads(hold.read_text(encoding="utf-8"))
    assert {"row-0", "row-1"} <= set(entry["holds"][0]["item_ids"])
    assert "durable baseline row" not in hold.read_text(encoding="utf-8")
    assert recovery_path.exists()
