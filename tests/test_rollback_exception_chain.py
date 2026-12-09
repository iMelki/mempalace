"""A failed purge followed by a failed rollback must keep the original failure visible.

The FAIL record carries exception types only. Message text goes to stderr and the
exception chain, never into the receipt.
"""

import copy
import json

import pytest

from test_write_receipts import (
    _long_source_text,
    _MemoryCollection,
    _store_and_run,
)

import mempalace.miner as miner_module
from mempalace.miner import process_file
from mempalace.write_receipts import ReceiptError


def _purge_then_rollback_failure(tmp_path, monkeypatch):
    """Rewrite a source after a direct writer adds a row, so purge and rollback both refuse."""
    project = tmp_path / "project"
    project.mkdir()
    source = project / "chain.md"
    source.write_text(_long_source_text("before"), encoding="utf-8")
    _, store, first_run = _store_and_run(tmp_path, config={"pipeline": "chain"})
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
    baseline_metadata = copy.deepcopy(next(iter(collection.rows.values()))[1])
    source.write_text(_long_source_text("after"), encoding="utf-8")
    second_run = store.create_run(caller="test-runner", mode="test", config={"pipeline": "chain"})
    original_prepare = store.prepare_rewrite_recovery

    def prepare_then_race(**prepare_kwargs):
        path = original_prepare(**prepare_kwargs)
        collection.upsert(
            documents=["direct writer arrived after the durable snapshot"],
            ids=["direct-writer-row"],
            metadatas=[baseline_metadata],
        )
        return path

    monkeypatch.setattr(store, "prepare_rewrite_recovery", prepare_then_race)
    seen_rollback_failures = []
    original_rollback = miner_module.rollback_managed_source_rows

    def recording_rollback(*args, **rollback_kwargs):
        try:
            return original_rollback(*args, **rollback_kwargs)
        except Exception as exc:
            seen_rollback_failures.append(exc)
            raise

    monkeypatch.setattr(miner_module, "rollback_managed_source_rows", recording_rollback)
    with pytest.raises(ReceiptError, match="rollback failed") as excinfo:
        process_file(receipt_run=second_run, **kwargs)
    return store, excinfo.value, seen_rollback_failures[0]


def _fail_event(store):
    paths = sorted(store.events_dir.rglob("*-fail.json"))
    assert paths, "no FAIL event was written"
    return paths[-1].read_text(encoding="utf-8")


def test_both_failure_types_reach_stderr_and_the_fail_record_without_message_text(
    tmp_path, monkeypatch, capsys
):
    store, error, rollback = _purge_then_rollback_failure(tmp_path, monkeypatch)

    purge = error.__cause__
    purge_type = f"{type(purge).__module__}.{type(purge).__qualname__}"
    rollback_type = f"{type(rollback).__module__}.{type(rollback).__qualname__}"
    purge_text, rollback_text = str(purge), str(rollback)
    assert purge_text and rollback_text

    stderr = capsys.readouterr().err
    assert purge_type in stderr and purge_text in stderr

    # The raised error names the rollback failure and shows the original failure as its cause.
    assert rollback_type in str(error) and rollback_text in str(error)
    assert purge is not None
    if hasattr(error, "__notes__"):
        assert purge_text in " ".join(error.__notes__)

    raw = _fail_event(store)
    event = json.loads(raw)
    record = event["errors"][-1]
    assert record["stage"] == "rollback-existing"
    assert record["cause_types"] == [purge_type, rollback_type]
    assert purge_text not in raw and rollback_text not in raw
    assert set(record) == {
        "type",
        "stage",
        "message_digest",
        "shared_message_identity",
        "cause_types",
    }
