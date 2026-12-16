"""A failed purge followed by a failed rollback must keep the original failure visible.

The FAIL record carries exception types only. Message text goes to stderr and the
exception chain, never into the receipt.
"""

import copy
import json
import sys
import traceback

import pytest

from test_write_receipts import (
    _long_source_text,
    _MemoryCollection,
    _store_and_run,
)

import mempalace.miner as miner_module
from mempalace.miner import ROLLBACK_FAILED_DIAGNOSTIC_ID, process_file
from mempalace.write_receipts import ReceiptError, ReceiptRecoveryError, sha256_text


class _BrokenStream:
    """A stderr whose write and flush both fail, like a closed pipe."""

    def write(self, _text):
        raise OSError("stderr is closed")

    def flush(self):
        raise OSError("stderr is closed")


def _purge_then_rollback_failure(
    tmp_path, monkeypatch, *, rollback_message=None, broken_stderr=False
):
    """Rewrite a source after a direct writer adds a row, so purge and rollback both refuse.

    ``rollback_message`` swaps the rollback failure for one with that text, and
    ``broken_stderr`` makes the stderr line unwritable.
    """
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
        if rollback_message is not None:
            failure = RuntimeError(rollback_message)
            seen_rollback_failures.append(failure)
            raise failure
        try:
            return original_rollback(*args, **rollback_kwargs)
        except Exception as exc:
            seen_rollback_failures.append(exc)
            raise

    monkeypatch.setattr(miner_module, "rollback_managed_source_rows", recording_rollback)
    if broken_stderr:
        monkeypatch.setattr(sys, "stderr", _BrokenStream())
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

    # Traceback chain: purge failure -> rollback failure -> the wrapper that is raised.
    assert error.__cause__ is rollback
    purge = rollback.__cause__
    assert purge is not None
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


def test_the_raised_traceback_shows_both_failures(tmp_path, monkeypatch):
    _store, error, rollback = _purge_then_rollback_failure(tmp_path, monkeypatch)

    # The chain itself, on every supported Python: wrapper -> rollback failure -> purge failure.
    assert error.__cause__ is rollback
    purge = rollback.__cause__
    assert isinstance(purge, ReceiptRecoveryError) and purge is not rollback
    assert "row set changed after durable snapshot publication; refusing purge" in str(purge)
    if sys.version_info < (3, 10):
        pytest.skip(
            "Python 3.9 traceback rendering omits this re-linked cause; the chain is asserted above"
        )

    rendered = "".join(traceback.format_exception(type(error), error, error.__traceback__))

    assert str(rollback) in rendered
    assert str(rollback.__cause__) in rendered  # the purge failure, shown as the first cause
    assert rendered.index(str(rollback.__cause__)) < rendered.index(str(rollback))


def test_a_broken_stderr_does_not_hide_either_error_or_skip_the_receipt(tmp_path, monkeypatch):
    store, error, rollback = _purge_then_rollback_failure(tmp_path, monkeypatch, broken_stderr=True)

    assert "rollback failed" in str(error)  # the right error still propagates
    assert error.__cause__ is rollback and rollback.__cause__ is not None
    record = json.loads(_fail_event(store))["errors"][-1]  # and the receipt is still FAIL
    assert record["stage"] == "rollback-existing"
    assert len(record["cause_types"]) == 2


def test_the_fail_record_carries_no_digest_of_the_rollback_message(tmp_path, monkeypatch):
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    first = _purge_then_rollback_failure(
        tmp_path / "one", monkeypatch, rollback_message="rollback refused: /secret/path/one.md"
    )
    second = _purge_then_rollback_failure(
        tmp_path / "two", monkeypatch, rollback_message="rollback refused: different text 4821"
    )

    records = [json.loads(_fail_event(store))["errors"][-1] for store, _e, _r in (first, second)]

    assert records[0]["message_digest"] == records[1]["message_digest"]
    assert records[0]["message_digest"] == sha256_text(ROLLBACK_FAILED_DIAGNOSTIC_ID)
    assert records[0]["cause_types"] == records[1]["cause_types"]
    for (store, error, rollback), record in zip((first, second), records):
        assert sha256_text(str(error)) != record["message_digest"]
        assert sha256_text(str(rollback)) != record["message_digest"]
