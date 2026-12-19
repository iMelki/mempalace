"""Purge-state durability and ordering (PR #103 review follow-ups)."""

import json
import os
from pathlib import Path

import pytest
from test_purge_by_id import _Crash, _multi_row_source, _purge, _rollback

import mempalace.write_receipts as write_receipts_module
from mempalace.write_receipts import ReceiptRecoveryError, ReceiptStore


def test_row_whose_progress_write_failed_is_not_reinserted_by_the_failure_path(
    tmp_path, monkeypatch
):
    # The first row's attempt record cannot be written and, at that moment, the row
    # disappears outside this purge. No delete was sent for it, so the purge's own
    # failure handling must not reinsert it and call the capture unchanged.
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    first = sorted(collection.rows)[0]
    real_write = write_receipts_module._atomic_write_json

    def write(path, *args, **kwargs):
        if str(path).endswith(".purge-progress.drawers"):
            record = args[0] if args else kwargs.get("value")
            if record["started"] == 1:
                collection.rows.pop(first)
                raise OSError("record refused")
        return real_write(path, *args, **kwargs)

    monkeypatch.setattr(write_receipts_module, "_atomic_write_json", write)

    with pytest.raises(ReceiptRecoveryError, match="restore-failed"):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert collection.delete_arguments == []  # no delete was ever sent
    assert first not in collection.rows  # and the purge did not reinsert the row


def test_crash_after_the_plan_is_published_leaves_a_recoverable_zero_progress(
    tmp_path, monkeypatch
):
    # A hard exit right after the planned record is on disk: no delete ran, so a restart
    # must be able to roll back (restoring nothing) instead of refusing a plan that has
    # no progress record.
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    rows_before = dict(collection.rows)
    real_write = write_receipts_module._atomic_write_json

    def write(path, *args, **kwargs):
        result = real_write(path, *args, **kwargs)
        record = args[0] if args else kwargs.get("value")
        if str(path).endswith(".purge-record") and any(
            entry.get("state") == "planned" for entry in record["collections"].values()
        ):
            raise _Crash()
        return result

    monkeypatch.setattr(write_receipts_module, "_atomic_write_json", write)
    with pytest.raises(_Crash):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)
    monkeypatch.undo()

    progress = recovery_path.with_name(recovery_path.name + ".purge-progress.drawers")
    assert json.loads(progress.read_text(encoding="utf-8"))["started"] == 0
    assert collection.delete_arguments == []

    write_receipts_module._PURGE_STATE.clear()
    _rollback(ReceiptStore(store.palace_path), collection, baseline, snapshot, recovery_path)
    assert collection.rows == rows_before


def test_purge_progress_whose_directory_sync_fails_does_not_authorize_a_delete(
    tmp_path, monkeypatch
):
    # The progress file is replaced but its directory entry cannot be made durable. That
    # record cannot authorize a delete: after a power loss recovery could see none.
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path
    )
    progress = recovery_path.with_name(recovery_path.name + ".purge-progress.drawers")
    if os.name == "nt":
        # Windows makes the entry durable in the move itself (MoveFileEx with
        # MOVEFILE_WRITE_THROUGH) and has no directory fsync: the file is moved into
        # place, then the write-through reports failure.
        real_move = write_receipts_module._windows_move_file_write_through

        def move(source, destination, **kwargs):
            real_move(source, destination, **kwargs)
            if Path(destination).resolve() == progress.resolve():
                raise OSError("write-through move failed")

        monkeypatch.setattr(write_receipts_module, "_windows_move_file_write_through", move)
    else:
        real_sync = write_receipts_module._fsync_directory

        def sync(path):
            if progress.exists() and Path(path) == progress.parent:
                raise OSError("directory sync failed")
            return real_sync(path)

        monkeypatch.setattr(write_receipts_module, "_fsync_directory", sync)

    with pytest.raises(ReceiptRecoveryError, match="could not record the purge plan"):
        _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert collection.delete_arguments == []
    assert write_receipts_module._PURGE_STATE[str(recovery_path)] == "unverified"


def test_purge_state_records_are_published_with_durable_proof(tmp_path, monkeypatch):
    store, collection, source_locator, baseline, snapshot, recovery_path = _multi_row_source(
        tmp_path, bare_first=True
    )
    durable = {}
    real_write = write_receipts_module._atomic_write_json

    def write(path, *args, **kwargs):
        name = Path(path).name
        for suffix in (".purge-record", ".purge-progress.drawers", ".hold"):
            if name.endswith(suffix):
                durable.setdefault(suffix, set()).add(bool(kwargs.get("durable")))
        return real_write(path, *args, **kwargs)

    monkeypatch.setattr(write_receipts_module, "_atomic_write_json", write)
    _purge(store, collection, source_locator, baseline, snapshot, recovery_path)

    assert durable == {
        ".purge-record": {True},
        ".purge-progress.drawers": {True},
        ".hold": {True},
    }
