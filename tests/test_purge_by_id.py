"""The managed purge deletes by id after an in-Python content check, never by document filter.

A ``where_document`` condition is evaluated by scanning every document in the collection
(about 88 MB read per delete at 100k documents), whatever ``ids`` says. The purge instead
reads the candidate row by id under the exclusive write lock, compares it with the
validated snapshot in Python, and deletes only that id.
"""

import pytest
from test_write_receipts import (
    _begin_recovery_rewrite,
    _managed_write_scope,
    _MemoryCollection,
    _seed_receipted_recovery_source,
)

import mempalace.write_receipts as write_receipts_module
from mempalace.write_receipts import (
    META_OUTPUT_CONTENT_HASH,
    ReceiptRecoveryError,
    purge_managed_source_snapshot,
    sha256_bytes,
    snapshot_managed_source_rows,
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


def _legacy_source(tmp_path, hash_state):
    """A receipted source whose baseline row is unstamped ("legacy") or has a stale hash."""
    _, store, seeded, source_locator, baseline, _ = _seed_receipted_recovery_source(tmp_path)
    collection = _recording_copy(seeded)
    document, metadata = collection.rows["baseline-row"]
    metadata = dict(metadata)
    if hash_state == "legacy":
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
    original_delete_rows = write_receipts_module._delete_validated_collection_rows
    swapped = []

    def swap_content_then_delete(*args, **kwargs):
        # Validation is done; a direct writer now changes the row before the per-row read.
        swapped.append(True)
        _document, metadata = collection.rows["baseline-row"]
        collection.rows["baseline-row"] = ("replaced by a direct writer", metadata)
        return original_delete_rows(*args, **kwargs)

    monkeypatch.setattr(
        write_receipts_module, "_delete_validated_collection_rows", swap_content_then_delete
    )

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
