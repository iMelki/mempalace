"""The managed purge deletes by id after an in-Python content check, never by document filter.

A ``where_document`` condition is evaluated by scanning every document in the collection
(about 88 MB read per delete at 100k documents), whatever ``ids`` says. The purge instead
reads the candidate row by id under the exclusive write lock, compares it with the
validated snapshot in Python, and deletes only that id.
"""

import copy
import hashlib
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

import mempalace.miner as miner_module
import mempalace.write_receipts as write_receipts_module
from mempalace.miner import process_file
from mempalace.write_receipts import (
    META_OUTPUT_CONTENT_HASH,
    ReceiptConflictError,
    ReceiptRecoveryError,
    ReceiptStore,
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


def test_purge_removes_exactly_the_matching_ids_and_sends_no_document_filter(tmp_path):
    store, collection, source_locator, baseline, snapshot, recovery_path = _legacy_source(
        tmp_path, "legacy"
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


def _multi_row_source(tmp_path, count=3, bare_first=False, closets=None):
    """A receipted source with ``count`` content-hashed baseline rows (a verified purge).

    With ``bare_first`` the first row loses its content hash, so it cannot be pinned.
    """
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
    if bare_first:
        document, metadata = collection.rows["row-0"]
        metadata = {k: v for k, v in metadata.items() if k != META_OUTPUT_CONTENT_HASH}
        collection.rows["row-0"] = (document, metadata)
    snapshot = snapshot_managed_source_rows(
        collection,
        source_file=source_locator,
        source_identity=baseline["source"]["identity"],
        local_path=False,
    )
    extra = None
    if closets is not None:
        extra = {
            "closets": snapshot_managed_source_rows(
                closets,
                source_file=source_locator,
                source_identity=baseline["source"]["identity"],
                local_path=False,
            )
        }
    _, recovery_path = _begin_recovery_rewrite(
        store, source_locator, baseline, snapshot, extra_snapshots=extra
    )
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

    # The delete removes nothing, but the row now differs from its capture, so the purge
    # cannot call the collection unchanged: it reports restore-failed and leaves the row.
    with pytest.raises(ReceiptRecoveryError, match="restore-failed") as raised:
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert "did not remove the validated row" in str(raised.value)
    assert recovery_path.with_name(recovery_path.name + ".restore-failed").exists()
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
    assert entry["collections"]["drawers"]["item_ids"] == ["baseline-row"]
    assert entry["collections"]["drawers"]["kind"] == "legacy-skip"
    assert entry["receipt_id"]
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
    assert entry["collections"]["drawers"]["item_ids"] == ["unstamped-legacy"]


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


def test_failed_restore_reports_restore_failed_and_writes_a_record(tmp_path):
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
    record_path = recovery_path.with_name(recovery_path.name + ".restore-failed")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert "row-0" in record["item_ids"]
    assert "durable baseline row" not in record_path.read_text(encoding="utf-8")
    assert not recovery_path.with_name(recovery_path.name + ".hold").exists()  # different kind
    assert recovery_path.exists()


def test_stale_hash_row_is_held_even_when_its_document_could_change_unseen(tmp_path):
    """A hash that is not the hash of the document cannot protect that document.

    The document may change while the metadata the filter checks stays the same, so the
    row is held and no delete is ever sent for it.
    """
    store, collection, source_locator, baseline, snapshot, recovery_path = _legacy_source(
        tmp_path, "stale"
    )
    before = copy.deepcopy(collection.rows)

    deleted = _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert deleted == []
    assert collection.delete_arguments == []
    assert collection.rows == before
    entry = json.loads(recovery_path.with_name(recovery_path.name + ".hold").read_text("utf-8"))
    assert entry["collections"]["drawers"]["item_ids"] == ["baseline-row"]


def test_hold_that_cannot_be_written_stops_the_purge_before_any_delete(tmp_path, monkeypatch):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path, bare_first=True
    )
    before = copy.deepcopy(collection.rows)

    real_write = write_receipts_module._atomic_write_json

    def refuse(path, *args, **kwargs):
        if str(path).endswith(".hold"):
            raise OSError("disk refused the hold")
        return real_write(path, *args, **kwargs)

    monkeypatch.setattr(write_receipts_module, "_atomic_write_json", refuse)

    with pytest.raises(ReceiptRecoveryError, match="could not record the purge hold"):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert collection.delete_arguments == []
    assert collection.rows == before


def _held_ids(store, recovery_path, baseline, collection):
    recovery = write_receipts_module._load_rewrite_recovery(
        recovery_path, expected_source_identity=baseline["source"]["identity"]
    )
    return write_receipts_module._verified_held_ids(recovery, "drawers", collection)


def test_finalization_exempts_a_held_row_only_while_it_equals_its_snapshot_row(tmp_path):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path, bare_first=True
    )
    deleted = _purge(store, collection, source_locator, baseline, snapshot, recovery_path)
    assert deleted == ["row-1", "row-2"]
    assert _held_ids(store, recovery_path, baseline, collection) == {"row-0"}

    document, metadata = collection.rows["row-0"]
    collection.rows["row-0"] = (document + " replaced", metadata)
    with pytest.raises(ReceiptRecoveryError, match="missing or was replaced"):
        _held_ids(store, recovery_path, baseline, collection)

    collection.rows.pop("row-0")
    with pytest.raises(ReceiptRecoveryError, match="missing or was replaced"):
        _held_ids(store, recovery_path, baseline, collection)


def test_a_hold_bound_to_another_rewrite_exempts_nothing(tmp_path):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path, bare_first=True
    )
    _purge(store, collection, source_locator, baseline, snapshot, recovery_path)
    hold = recovery_path.with_name(recovery_path.name + ".hold")
    record = json.loads(hold.read_text(encoding="utf-8"))
    record["receipt_id"] = "00000000-0000-4000-8000-000000000000"
    hold.write_text(json.dumps(record), encoding="utf-8")

    assert _held_ids(store, recovery_path, baseline, collection) == set()


def test_restore_failed_record_blocks_finalization(tmp_path):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    recovery_path.with_name(recovery_path.name + ".restore-failed").write_text("{}", "utf-8")

    with pytest.raises(ReceiptRecoveryError, match="restore-failed record exists"):
        _held_ids(store, recovery_path, baseline, collection)


def test_rollback_reports_restore_failed_when_a_surviving_row_was_changed(tmp_path):
    """The second row is changed by another writer before the failure; it must not read as unchanged."""
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    real_delete = collection.delete
    state = {"calls": 0}

    def delete(*, ids=None, where=None, where_document=None):
        state["calls"] += 1
        if state["calls"] == 2:
            document, metadata = collection.rows["row-1"]
            collection.rows["row-1"] = ("changed by another writer", metadata)
            raise RuntimeError("store went away during the second delete")
        return real_delete(ids=ids, where=where, where_document=where_document)

    collection.delete = delete

    with pytest.raises(ReceiptRecoveryError, match="restore-failed") as raised:
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert "restore-unverified" in str(raised.value)
    assert collection.rows["row-1"][0] == "changed by another writer"  # left untouched
    assert "row-0" in collection.rows  # the deleted row was put back
    record_path = recovery_path.with_name(recovery_path.name + ".restore-failed")
    assert json.loads(record_path.read_text(encoding="utf-8"))["item_ids"] == ["row-1"]
    assert recovery_path.exists()


def _collision_setup(tmp_path, *, legacy_source=None):
    """A mined source plus an unstamped legacy row sitting on a future output id."""
    project = tmp_path / "project"
    project.mkdir()
    source = project / "collide.md"
    source.write_text(_long_source_text("first", lines=30), encoding="utf-8")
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
    old_chunks = len(collection.rows)
    canonical = next(iter(collection.rows.values()))[1]["source_file"]
    colliding = (
        "drawer_project_general_"
        + hashlib.sha256((canonical + str(old_chunks)).encode()).hexdigest()[:24]
    )
    legacy_row = (
        "legacy text",
        {"source_file": legacy_source or canonical, "wing": "project", "room": "general"},
    )
    collection.rows[colliding] = legacy_row
    source.write_text(_long_source_text("second", lines=300), encoding="utf-8")
    second_run = store.create_run(caller="test-runner", mode="test", config={"pipeline": "same"})
    return store, collection, kwargs, second_run, colliding, legacy_row


def test_held_row_with_a_generated_output_id_is_replaced_by_that_output(tmp_path):
    """The normal re-mine of legacy drawers: the same source's row at an output id is replaced."""
    store, collection, kwargs, second_run, colliding, legacy_row = _collision_setup(tmp_path)

    drawers, _ = process_file(receipt_run=second_run, **kwargs)

    assert drawers > 0
    document, metadata = collection.rows[colliding]
    assert "second" in document and document != legacy_row[0]
    assert metadata.get("write_receipt_id")  # now a stamped output of the new receipt
    holds = list(store.recoveries_dir.glob("*/*.hold"))
    assert len(holds) == 1
    entry = json.loads(holds[0].read_text(encoding="utf-8"))["collections"]["drawers"]
    replaced = entry["replaced_by_output"][colliding]
    assert replaced["state"] == "replaced-by-output"
    assert replaced["document"] == legacy_row[0]  # the full legacy snapshot is on record
    assert replaced["metadata"] == legacy_row[1]
    assert replaced["source_file"] == legacy_row[1]["source_file"]


def test_cross_source_collision_is_still_refused(tmp_path):
    store, collection, kwargs, second_run, colliding, legacy_row = _collision_setup(
        tmp_path, legacy_source="logical://some/other/source"
    )
    before = copy.deepcopy(collection.rows)

    with pytest.raises(ReceiptConflictError, match="owned by another source"):
        process_file(receipt_run=second_run, **kwargs)

    assert collection.rows == before  # the other source's row and this source's rows are intact


def test_failure_after_the_replacing_upsert_restores_the_legacy_snapshot(tmp_path, monkeypatch):
    store, collection, kwargs, second_run, colliding, legacy_row = _collision_setup(tmp_path)
    before = copy.deepcopy(collection.rows)

    def fail_readback(*args, **kwargs):
        # The upsert has already replaced the held row when this runs.
        assert collection.rows[colliding][0] != legacy_row[0]
        raise RuntimeError("readback failed after the upsert")

    monkeypatch.setattr(write_receipts_module, "_verify_managed_write_readback", fail_readback)

    with pytest.raises(RuntimeError, match="readback failed after the upsert"):
        process_file(receipt_run=second_run, **kwargs)

    assert collection.rows[colliding] == legacy_row  # restored exactly
    assert collection.rows == before  # and read back: the whole source is as it was
    # The hold entry no longer says the row was replaced: the replacement was rolled back.
    hold = next(iter(store.recoveries_dir.glob("*/*.hold")))
    replaced = json.loads(hold.read_text(encoding="utf-8"))["collections"]["drawers"][
        "replaced_by_output"
    ]
    assert [record["state"] for record in replaced.values()] == ["rolled-back"]


def test_replaced_held_row_that_finalize_sees_unchanged_fails_verification(tmp_path, monkeypatch):
    store, collection, kwargs, second_run, colliding, legacy_row = _collision_setup(tmp_path)
    real_finalize = ReceiptStore.finalize_rewrite_recovery

    def stale_then_finalize(self, *args, **kw):
        collection.rows[colliding] = legacy_row  # the replacement did not stick
        return real_finalize(self, *args, **kw)

    monkeypatch.setattr(ReceiptStore, "finalize_rewrite_recovery", stale_then_finalize)

    with pytest.raises(ReceiptRecoveryError):
        process_file(receipt_run=second_run, **kwargs)


def test_a_held_id_that_is_a_committed_output_is_never_exempted(tmp_path):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path, bare_first=True
    )
    _purge(store, collection, source_locator, baseline, snapshot, recovery_path)
    recovery = write_receipts_module._load_rewrite_recovery(
        recovery_path, expected_source_identity=baseline["source"]["identity"]
    )
    collection.rows["row-0"] = ("the new output", {"source_file": source_locator})

    exempt = write_receipts_module._verified_held_ids(
        recovery, "drawers", collection, outputs=["row-0"]
    )

    assert exempt == set()  # not exempt, and its replacement is not mistaken for tampering


def test_rollback_never_reinserts_a_row_whose_delete_was_not_attempted(tmp_path):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    real_delete = collection.delete
    state = {"calls": 0}

    def delete(*, ids=None, where=None, where_document=None):
        state["calls"] += 1
        if state["calls"] == 2:
            collection.rows.pop("row-2")  # a later, not yet attempted row vanishes
            raise RuntimeError("store went away during the second delete")
        return real_delete(ids=ids, where=where, where_document=where_document)

    collection.delete = delete

    with pytest.raises(ReceiptRecoveryError, match="restore-failed") as raised:
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert "row-2" not in collection.rows  # NOT reinserted
    assert "row-0" in collection.rows  # the attempted delete was restored
    assert "row-1" in collection.rows
    assert "restore-failed record written" in str(raised.value)
    record_path = recovery_path.with_name(recovery_path.name + ".restore-failed")
    assert json.loads(record_path.read_text(encoding="utf-8"))["item_ids"] == ["row-2"]


def test_restore_failed_error_does_not_claim_a_record_when_the_write_failed(tmp_path, monkeypatch):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    real_delete = collection.delete
    real_write = write_receipts_module._atomic_write_json
    state = {"calls": 0}

    def delete(*, ids=None, where=None, where_document=None):
        state["calls"] += 1
        if state["calls"] == 2:
            collection.rows["row-1"] = ("changed by another writer", collection.rows["row-1"][1])
            raise RuntimeError("store went away during the second delete")
        return real_delete(ids=ids, where=where, where_document=where_document)

    def write(path, *args, **kwargs):
        if str(path).endswith(".restore-failed"):
            raise OSError("sidecar refused")
        return real_write(path, *args, **kwargs)

    collection.delete = delete
    monkeypatch.setattr(write_receipts_module, "_atomic_write_json", write)

    with pytest.raises(ReceiptRecoveryError, match="restore-failed") as raised:
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert "could NOT be written" in str(raised.value)
    assert "record written" not in str(raised.value)
    assert not recovery_path.with_name(recovery_path.name + ".restore-failed").exists()


def _tamper_hold(store, edit):
    hold = next(iter(store.recoveries_dir.glob("*/*.hold")))
    record = json.loads(hold.read_text(encoding="utf-8"))
    edit(record["collections"]["drawers"])
    hold.write_text(json.dumps(record), encoding="utf-8")


def test_hold_bound_to_a_different_snapshot_refuses_the_replacing_write(tmp_path, monkeypatch):
    store, collection, kwargs, second_run, colliding, legacy_row = _collision_setup(tmp_path)
    before = copy.deepcopy(collection.rows)
    real_write = miner_module.write_receipted_collection_batch

    def tamper_then_write(*args, **kw):
        _tamper_hold(store, lambda entry: entry.update(snapshot_digest="sha256:" + "0" * 64))
        return real_write(*args, **kw)

    monkeypatch.setattr(miner_module, "write_receipted_collection_batch", tamper_then_write)

    with pytest.raises(ReceiptRecoveryError, match="not bound to the recovery snapshot"):
        process_file(receipt_run=second_run, **kwargs)

    assert collection.rows == before  # nothing was replaced, and the source was rolled back


def test_replacement_record_that_does_not_read_back_equal_refuses_the_write(tmp_path, monkeypatch):
    """Right ids with wrong persisted state (or snapshot bytes) must not authorize the upsert."""
    store, collection, kwargs, second_run, colliding, legacy_row = _collision_setup(tmp_path)
    before = copy.deepcopy(collection.rows)
    real_store = write_receipts_module._store_hold_collections

    def store_with_altered_snapshot(path, *, collections, **kw):
        collections = copy.deepcopy(dict(collections))
        for entry in collections.values():
            for record in (entry.get("replaced_by_output") or {}).values():
                record["document"] = "not the legacy document"
        return real_store(path, collections=collections, **kw)

    monkeypatch.setattr(
        write_receipts_module, "_store_hold_collections", store_with_altered_snapshot
    )

    with pytest.raises(ReceiptRecoveryError, match="did not read back"):
        process_file(receipt_run=second_run, **kwargs)

    assert collection.rows == before


def test_miner_rollback_never_reinserts_a_row_whose_delete_was_not_attempted(tmp_path):
    """End to end: the purge fails mid-way and an unattempted row has vanished; the miner's
    own snapshot rollback must not put it back."""
    project = tmp_path / "project"
    project.mkdir()
    source = project / "midpurge.md"
    source.write_text(_long_source_text("first", lines=120), encoding="utf-8")
    _, store, first_run = _store_and_run(tmp_path, config={"pipeline": "same"})
    collection = _RecordingCollection()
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
    baseline_ids = sorted(collection.rows)
    assert len(baseline_ids) >= 3
    source.write_text(_long_source_text("second", lines=120), encoding="utf-8")
    second_run = store.create_run(caller="test-runner", mode="test", config={"pipeline": "same"})
    real_delete = collection.delete
    seen = []
    vanished = []

    def delete(*, ids=None, where=None, where_document=None):
        seen.extend(ids or [])
        if len(seen) == 2:
            # The second delete fails, and a row that was never attempted disappears.
            victim = next(item_id for item_id in baseline_ids if item_id not in seen)
            collection.rows.pop(victim)
            vanished.append(victim)
            raise RuntimeError("store went away during the second delete")
        return real_delete(ids=ids, where=where, where_document=where_document)

    collection.delete = delete

    with pytest.raises(Exception):  # the purge failure, plus a failed rollback verification
        process_file(receipt_run=second_run, **kwargs)

    assert vanished
    assert vanished[0] not in collection.rows  # never reinserted by any path


class _Crash(BaseException):
    """A process death: not an Exception, so no handler in the purge runs."""


def _rollback(store, collection, baseline, snapshot, recovery_path):
    recovery = write_receipts_module._load_rewrite_recovery(
        recovery_path, expected_source_identity=baseline["source"]["identity"]
    )
    with _managed_write_scope(store):
        return write_receipts_module.rollback_managed_source_rows(
            collection,
            snapshot,
            recovery_path=recovery_path,
            collection_name="drawers",
            source_identity=baseline["source"]["identity"],
            receipt_id=recovery.receipt_id,
        )


def test_row_that_vanishes_in_the_pre_delete_read_is_never_reinserted(tmp_path, monkeypatch):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    real_rows = write_receipts_module._collection_rows_for_ids
    state = {"armed": True}

    def vanishing_rows(coll, ids, **kw):
        if state["armed"] and list(ids) == ["row-1"] and kw.get("include_embeddings"):
            state["armed"] = False
            coll.rows.pop("row-1")  # a validated row disappears in the pre-delete read
        return real_rows(coll, ids, **kw)

    monkeypatch.setattr(write_receipts_module, "_collection_rows_for_ids", vanishing_rows)

    with pytest.raises(ReceiptRecoveryError, match="disappeared before conditional deletion"):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)
    assert collection.delete_arguments == []

    with pytest.raises(Exception):  # the snapshot readback cannot pass without row-1
        _rollback(store, collection, baseline, snapshot, recovery_path)

    assert "row-1" not in collection.rows  # nothing was reinserted
    assert recovery_path.exists()  # and recovery stays pending


def test_purge_plan_that_cannot_be_written_stops_the_purge_before_any_delete(tmp_path, monkeypatch):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    real_write = write_receipts_module._atomic_write_json

    def write(path, *args, **kwargs):
        if str(path).endswith(".purge-record"):
            raise OSError("record refused")
        return real_write(path, *args, **kwargs)

    monkeypatch.setattr(write_receipts_module, "_atomic_write_json", write)

    with pytest.raises(ReceiptRecoveryError, match="could not record the purge start"):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert collection.delete_arguments == []
    collection.rows.pop("row-2")  # a row then vanishes; with no record, rollback must refuse
    with pytest.raises(ReceiptRecoveryError, match="unverified, missing or unreadable"):
        _rollback(store, collection, baseline, snapshot, recovery_path)
    assert "row-2" not in collection.rows


def test_attempt_record_that_cannot_be_updated_makes_restoration_refuse(tmp_path, monkeypatch):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    real_write = write_receipts_module._atomic_write_json

    def write(path, *args, **kwargs):
        if str(path).endswith(".purge-progress.drawers") and kwargs.get("immutable") is False:
            record = args[0] if args else kwargs.get("value")
            if record["started"] == 2:  # the record for the second delete cannot be written
                collection.rows.pop("row-2")  # and a later row, never attempted, vanishes
                raise OSError("record refused")
        return real_write(path, *args, **kwargs)

    monkeypatch.setattr(write_receipts_module, "_atomic_write_json", write)

    with pytest.raises(ReceiptRecoveryError, match="restore-failed"):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)
    with pytest.raises(ReceiptRecoveryError, match="unverified, missing or unreadable"):
        _rollback(store, collection, baseline, snapshot, recovery_path)

    assert "row-2" not in collection.rows  # restoration refused, nothing was reinserted


def test_held_row_that_disappears_after_a_completed_purge_is_not_reinserted(tmp_path):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path, bare_first=True
    )
    deleted = _purge(store, collection, source_locator, baseline, snapshot, recovery_path)
    assert deleted == ["row-1", "row-2"]
    collection.rows.pop("row-0")  # the held row disappears; a later write then fails

    with pytest.raises(Exception):  # rollback cannot verify the snapshot without it
        _rollback(store, collection, baseline, snapshot, recovery_path)

    assert "row-0" not in collection.rows  # a held row is not in the purge record
    assert "row-1" in collection.rows and "row-2" in collection.rows  # planned rows are restored


def test_crash_between_the_record_and_the_first_delete_restores_only_recorded_ids(
    tmp_path, monkeypatch
):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path, bare_first=True
    )

    def crash(*args, **kwargs):
        raise _Crash()

    monkeypatch.setattr(write_receipts_module, "_delete_collection_row_by_id", crash)
    with pytest.raises(_Crash):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)
    monkeypatch.undo()
    # After the "restart": the held row disappeared and an unplanned vanishing must not be
    # papered over by reinserting it.
    collection.rows.pop("row-0")
    reopened = ReceiptStore(store.palace_path)

    with _managed_write_scope(reopened):
        with pytest.raises(Exception):
            reopened.reconcile_pending_rewrites(
                {"drawers": collection}, source_identity=baseline["source"]["identity"]
            )

    assert "row-0" not in collection.rows
    assert recovery_path.exists()


def test_corrupt_hold_refuses_the_rolled_back_marking(tmp_path, monkeypatch):
    store, collection, kwargs, second_run, colliding, legacy_row = _collision_setup(tmp_path)

    def corrupt_hold_then_fail(*args, **kw):
        hold = next(iter(store.recoveries_dir.glob("*/*.hold")))
        hold.write_text("{not json", encoding="utf-8")
        raise RuntimeError("readback failed after the upsert")

    monkeypatch.setattr(
        write_receipts_module, "_verify_managed_write_readback", corrupt_hold_then_fail
    )

    with pytest.raises(Exception):
        process_file(receipt_run=second_run, **kwargs)

    # The corrupt hold refused the rollback before any row was touched, and recovery stays
    # pending instead of the marking being silently skipped.
    assert collection.rows[colliding][0] != legacy_row[0]
    assert list(store.recoveries_dir.glob("*/*.json"))


def _fresh_process_reconcile(store, collection, baseline):
    """A restart: no in-memory purge state, a new store, then reconcile the pending rewrite."""
    write_receipts_module._PURGE_STATE.clear()
    reopened = ReceiptStore(store.palace_path)
    with _managed_write_scope(reopened):
        return reopened.reconcile_pending_rewrites(
            {"drawers": collection}, source_identity=baseline["source"]["identity"]
        )


def test_row_vanishing_in_the_first_validation_is_never_reinserted_by_the_miner(
    tmp_path, monkeypatch
):
    store, collection, kwargs, second_run, colliding, legacy_row = _collision_setup(tmp_path)
    baseline_ids = [i for i in collection.rows if i != colliding]
    victim = baseline_ids[0]
    real_validate = write_receipts_module._validate_managed_source_snapshot_current

    def vanish_then_validate(coll, *args, **kw):
        coll.rows.pop(victim)  # the row disappears during the very first validation
        return real_validate(coll, *args, **kw)

    monkeypatch.setattr(
        write_receipts_module, "_validate_managed_source_snapshot_current", vanish_then_validate
    )

    with pytest.raises(Exception):
        process_file(receipt_run=second_run, **kwargs)

    assert victim not in collection.rows  # the miner's rollback did not reinsert it


def test_purge_record_published_but_not_read_back_marks_the_purge_unverified(tmp_path, monkeypatch):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    real_read = write_receipts_module._read_purge_record
    calls = {"n": 0}

    def flaky_read(*args, **kw):
        calls["n"] += 1
        if calls["n"] == 4:  # the readback right after the plan was published
            return "invalid", {}
        return real_read(*args, **kw)

    monkeypatch.setattr(write_receipts_module, "_read_purge_record", flaky_read)

    with pytest.raises(ReceiptRecoveryError, match="could not record the purge plan"):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    # The marker is on disk, so a later successful read of the record does not authorize
    # restoration, in this process or after a restart.
    assert recovery_path.with_name(recovery_path.name + ".purge-unverified").exists()
    write_receipts_module._PURGE_STATE.clear()
    with pytest.raises(ReceiptRecoveryError, match="unverified, missing or unreadable"):
        _rollback(store, collection, baseline, snapshot, recovery_path)


def test_restart_after_a_failed_attempt_update_refuses(tmp_path, monkeypatch):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    real_write = write_receipts_module._atomic_write_json

    def write(path, *args, **kwargs):
        if str(path).endswith(".purge-progress.drawers"):
            record = args[0] if args else kwargs.get("value")
            if record["started"] == 2:
                collection.rows.pop("row-2")
                raise OSError("record refused")
        return real_write(path, *args, **kwargs)

    monkeypatch.setattr(write_receipts_module, "_atomic_write_json", write)
    with pytest.raises(ReceiptRecoveryError):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)
    monkeypatch.undo()

    with pytest.raises(Exception):
        _fresh_process_reconcile(store, collection, baseline)

    assert "row-2" not in collection.rows  # a restart did not paper over it
    assert recovery_path.exists()


def test_restart_after_a_failed_initial_write_refuses(tmp_path, monkeypatch):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    real_write = write_receipts_module._atomic_write_json

    def write(path, *args, **kwargs):
        if str(path).endswith(".purge-record"):
            raise OSError("record refused")
        return real_write(path, *args, **kwargs)

    monkeypatch.setattr(write_receipts_module, "_atomic_write_json", write)
    with pytest.raises(ReceiptRecoveryError, match="could not record the purge start"):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)
    monkeypatch.undo()
    collection.rows.pop("row-2")  # a row vanishes before the restart

    with pytest.raises(Exception):
        _fresh_process_reconcile(store, collection, baseline)

    assert "row-2" not in collection.rows  # missing record for a started purge: refused
    assert recovery_path.exists()


def test_mid_loop_crash_restores_only_the_rows_whose_attempt_began(tmp_path, monkeypatch):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    real_delete = write_receipts_module._delete_collection_row_by_id
    calls = {"n": 0}

    def crash_on_second(coll, kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise _Crash()
        return real_delete(coll, kwargs)

    monkeypatch.setattr(write_receipts_module, "_delete_collection_row_by_id", crash_on_second)
    with pytest.raises(_Crash):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)
    monkeypatch.undo()
    assert "row-0" not in collection.rows  # the first delete happened
    collection.rows.pop("row-2")  # a row whose attempt never began disappears

    with pytest.raises(Exception):
        _fresh_process_reconcile(store, collection, baseline)

    assert "row-0" in collection.rows  # an attempted row is restored
    assert "row-2" not in collection.rows  # an unattempted row is not


def test_reconcile_computes_every_collections_restore_set_before_mutating_any(tmp_path):
    closets = _MemoryCollection()
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path, closets=closets
    )
    _purge(store, collection, source_locator, baseline, snapshot, recovery_path)
    assert not {"row-0", "row-1", "row-2"} & set(collection.rows)
    # The closets entry claims a plan but its progress was never written: it must refuse,
    # and the drawers (whose own record is fine) must not have been restored first.
    record_path = recovery_path.with_name(recovery_path.name + ".purge-record")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["collections"]["closets"] = {"state": "planned", "planned": []}
    record_path.write_text(json.dumps(record), encoding="utf-8")
    write_receipts_module._PURGE_STATE.clear()
    reopened = ReceiptStore(store.palace_path)

    with _managed_write_scope(reopened):
        with pytest.raises(ReceiptRecoveryError, match="unverified, missing or unreadable"):
            reopened.reconcile_pending_rewrites(
                {"drawers": collection, "closets": closets},
                source_identity=baseline["source"]["identity"],
            )

    assert not {"row-0", "row-1", "row-2"} & set(collection.rows)  # drawers not restored


def test_purge_reuses_a_one_shot_source_alias_iterator(tmp_path):
    """A generator of aliases is read once and reused for every selector check."""
    source = tmp_path / "source.txt"
    source.write_text("hello source", encoding="utf-8")
    link = tmp_path / "alias-source.txt"
    link.symlink_to(source.name)
    canonical = write_receipts_module.canonical_source_locator(str(source), local_path=True)
    alias = str(link)
    bare = write_receipts_module._validated_source_aliases(
        canonical, local_path=True, source_aliases=()
    )
    widened = write_receipts_module._validated_source_aliases(
        canonical, local_path=True, source_aliases=(alias,)
    )
    assert tuple(widened) != tuple(bare)

    _, store, run = _store_and_run(tmp_path)
    source_hash = sha256_bytes(source.read_bytes())
    session = store.begin_source(
        run=run,
        source_locator=canonical,
        source_content_hash=source_hash,
        source_version_hash=source_hash,
        source_size_bytes=source.stat().st_size,
        adapter_name="alias-fixture",
        adapter_version="1",
        local_path=True,
    )
    collection = _MemoryCollection()
    document = "durable baseline row"
    metadata = stamp_output_metadata({"source_file": canonical}, session, document)
    collection.upsert(documents=[document], ids=["baseline-row"], metadatas=[metadata])
    session.record_output("baseline-row", document)
    session.set_expected(drawers=1)
    baseline = session.complete()
    snapshot = snapshot_managed_source_rows(
        collection,
        source_file=canonical,
        source_identity=baseline["source"]["identity"],
        local_path=True,
        source_aliases=(alias,),
    )
    rewrite = store.create_run(caller="test-runner", mode="test", config={"fixture": 2})
    replacement_hash = sha256_bytes(b"replacement source")
    rewrite_session = store.begin_source(
        run=rewrite,
        source_locator=canonical,
        source_content_hash=replacement_hash,
        source_version_hash=replacement_hash,
        source_size_bytes=18,
        adapter_name="alias-fixture",
        adapter_version="1",
        local_path=True,
    )
    rewrite_session.supersede(baseline, reason="test-rewrite")
    recovery_path = store.prepare_rewrite_recovery(
        session=rewrite_session,
        snapshots={"drawers": snapshot},
        source_file=canonical,
        local_path=True,
        source_aliases=(alias,),
        previous_receipt=baseline,
    )

    def aliases():
        yield alias

    with _managed_write_scope(store):
        deleted = purge_managed_source_snapshot(
            collection,
            snapshot,
            recovery_path=recovery_path,
            collection_name="drawers",
            source_file=canonical,
            source_identity=baseline["source"]["identity"],
            local_path=True,
            source_aliases=aliases(),
        )
    assert deleted == ["baseline-row"]


def test_a_purge_rejected_for_scope_does_not_reset_a_recorded_plan(tmp_path):
    store, collection, source_locator, baseline, snapshot, recovery_path = _legacy_source(
        tmp_path, "legacy"
    )
    recovery = write_receipts_module._load_rewrite_recovery(
        recovery_path, expected_source_identity=baseline["source"]["identity"]
    )
    assert write_receipts_module._write_purge_entry(
        recovery_path,
        receipt_id=recovery.receipt_id,
        source_identity=recovery.source_identity,
        collection_name="drawers",
        state="planned",
        planned=["baseline-row"],
    )
    write_receipts_module._PURGE_STATE.pop(str(recovery_path), None)

    with pytest.raises(ReceiptRecoveryError, match="exclusive palace write scope"):
        purge_managed_source_snapshot(
            collection,
            snapshot,
            recovery_path=recovery_path,
            collection_name="drawers",
            source_file=source_locator,
            source_identity=baseline["source"]["identity"],
            local_path=False,
        )

    status, collections = write_receipts_module._read_purge_record(
        write_receipts_module._purge_record_path(recovery_path),
        receipt_id=recovery.receipt_id,
        source_identity=recovery.source_identity,
    )
    assert status == "ok"
    assert collections["drawers"] == {"state": "planned", "planned": ["baseline-row"]}
    assert write_receipts_module._PURGE_STATE.get(str(recovery_path)) != "started"


def test_rollback_delete_does_not_erase_replaced_by_output(tmp_path):
    """Rollback deletes through the same hold publisher as a forward purge.

    An interrupted row with no version pin is held, and publishing that hold used to
    replace the collection entry, dropping replaced_by_output recorded for the rewrite.
    """
    from mempalace.palace import mine_palace_lock

    store, collection, source_locator, baseline, snapshot, recovery_path = _legacy_source(
        tmp_path, "bare"
    )
    recovery = write_receipts_module._load_rewrite_recovery(
        recovery_path, expected_source_identity=baseline["source"]["identity"]
    )
    stored = recovery.snapshots["drawers"]
    digest = write_receipts_module._snapshot_payload(stored)["manifest_digest"]
    document, metadata = collection.rows["baseline-row"]
    hold_path = recovery_path.with_name(recovery_path.name + ".hold")
    write_receipts_module._store_hold_collections(
        hold_path,
        receipt_id=recovery.receipt_id,
        source_identity=recovery.source_identity,
        collections={
            "drawers": {
                "snapshot_digest": digest,
                "kind": "legacy-skip",
                "reason": "recorded before the interrupted row was seen",
                "item_ids": ["baseline-row"],
                "replaced_by_output": {
                    "baseline-row": {
                        "state": "replaced-by-output",
                        "source_file": source_locator,
                        "document": document,
                        "metadata": dict(metadata),
                        "embedding": None,
                    }
                },
            }
        },
    )
    current = write_receipts_module._collection_rows_for_ids(
        collection, ["baseline-row"], include_embeddings=True
    )
    expected = write_receipts_module._validated_collection_row(
        "baseline-row", current["baseline-row"]
    )

    with write_receipts_module.managed_write_scope(
        store.palace_path, lock_factory=mine_palace_lock
    ) as scope:
        capability = write_receipts_module._ManagedPurgeCapability(
            authority=write_receipts_module._PURGE_AUTHORITY,
            lock_nonce=scope.nonce,
            palace_path=scope.palace_path,
            collection_identity=id(collection),
            recovery_path=recovery_path,
            receipt_id=recovery.receipt_id,
            source_identity=recovery.source_identity,
            collection_name="drawers",
            snapshot_digest=digest,
            rows=(expected,),
        )
        # What rollback_managed_source_rows calls. forward stays false.
        write_receipts_module._delete_validated_collection_rows(collection, capability)

    entry = json.loads(hold_path.read_text(encoding="utf-8"))["collections"]["drawers"]
    replaced = entry["replaced_by_output"]["baseline-row"]
    assert replaced["state"] == "replaced-by-output"
    assert replaced["document"] == document
