"""Offline writers act on the PalaceIdentity their write lock holds (PR #103 review).

A symlink retargeted, or a directory replaced, after the lock is taken must not send a
writer's opens or path-based mutations to a palace the lock does not cover.
"""

import os
import sqlite3
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

import mempalace.palace as palace_module
from mempalace import dedup, repair
from mempalace.palace import writes_under_palace_lock
from mempalace.palace_identity import PalaceIdentity, PalaceIdentityError

from test_repair import _seed_poisoned_max_seq_id, _seed_sqlite_replay_palace


def _symlinked_palaces(tmp_path):
    first, second = tmp_path / "palace-a", tmp_path / "palace-b"
    first.mkdir()
    second.mkdir()
    link = tmp_path / "palace"
    try:
        link.symlink_to(first, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    return link, first, second


def _retarget(link, target):
    link.unlink()
    link.symlink_to(target, target_is_directory=True)


def test_live_writer_receives_the_locked_identity_and_dry_run_the_path(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    seen = []

    @writes_under_palace_lock("test writer")
    def writer(palace_path, dry_run=False):
        seen.append(palace_path)

    writer(str(palace), dry_run=True)
    writer(str(palace))

    assert seen[0] == str(palace)
    assert isinstance(seen[1], PalaceIdentity)
    assert seen[1].path == os.path.realpath(palace)


def test_live_writer_with_no_path_gets_the_identity_of_the_default(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    seen = []

    @writes_under_palace_lock("test writer", lambda: str(palace))
    def writer(palace_path=None, dry_run=False):
        seen.append(palace_path)

    writer()

    assert isinstance(seen[0], PalaceIdentity)
    assert seen[0].path == os.path.realpath(palace)


@pytest.mark.parametrize("entry", ["dedup_palace", "apply_same_filename_dedup"])
def test_live_dedup_opens_the_locked_identity_not_the_path_again(tmp_path, monkeypatch, entry):
    link, first, second = _symlinked_palaces(tmp_path)
    opened = []

    class Backend:
        def get_collection(self, target, name):
            opened.append(target)
            _retarget(link, second)  # the link moves once the collection is being opened
            raise RuntimeError("stop after the open")

    monkeypatch.setattr(dedup, "ChromaBackend", Backend)

    with pytest.raises(RuntimeError, match="stop after the open"):
        getattr(dedup, entry)(palace_path=str(link), dry_run=False)

    assert isinstance(opened[0], PalaceIdentity)
    assert opened[0].path == os.path.realpath(first)


def test_rebuild_mutates_the_locked_directory_after_the_link_moves(tmp_path, monkeypatch):
    link, first, second = _symlinked_palaces(tmp_path)
    for target in (first, second):
        (target / "chroma.sqlite3").write_text(f"db of {target.name}")
    collection = MagicMock()
    collection.count.return_value = 1
    collection.get.return_value = {"ids": ["d1"], "documents": ["doc"], "metadatas": [{}]}
    backend = MagicMock()

    def get_collection(target, name):
        _retarget(link, second)  # the link moves after the lock and the first open
        return collection

    backend.get_collection.side_effect = get_collection
    monkeypatch.setattr(repair, "ChromaBackend", MagicMock(return_value=backend))
    monkeypatch.setattr(repair, "check_extraction_safety", lambda *a, **k: None)

    repair.rebuild_index(palace_path=str(link))

    (deleted_on, _), _ = backend.delete_collection.call_args
    (created_on, _), _ = backend.create_collection.call_args
    assert isinstance(deleted_on, PalaceIdentity)
    assert deleted_on.path == os.path.realpath(first)
    assert created_on is deleted_on
    assert (first / "chroma.sqlite3.backup").exists()  # the backup is of the locked palace
    assert not (second / "chroma.sqlite3.backup").exists()


def test_rebuild_refuses_when_the_locked_directory_is_replaced(tmp_path, monkeypatch):
    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").write_text("db")
    collection = MagicMock()
    collection.count.return_value = 1
    collection.get.return_value = {"ids": ["d1"], "documents": ["doc"], "metadatas": [{}]}
    backend = MagicMock()

    def get_collection(target, name):
        palace.rename(tmp_path / "retired")  # another directory takes the path
        palace.mkdir()
        (palace / "chroma.sqlite3").write_text("replacement")
        return collection

    backend.get_collection.side_effect = get_collection
    monkeypatch.setattr(repair, "ChromaBackend", MagicMock(return_value=backend))
    monkeypatch.setattr(repair, "check_extraction_safety", lambda *a, **k: None)

    with pytest.raises(PalaceIdentityError):
        repair.rebuild_index(palace_path=str(palace))

    backend.delete_collection.assert_not_called()
    assert not (palace / "chroma.sqlite3.backup").exists()
    assert (palace / "chroma.sqlite3").read_text() == "replacement"


def test_max_seq_id_repair_refuses_when_the_locked_directory_is_replaced(tmp_path, monkeypatch):
    palace = str(tmp_path / "palace")
    seg = _seed_poisoned_max_seq_id(palace)
    real_confirm = __import__("mempalace.migrate", fromlist=["x"]).confirm_destructive_action

    def replace_then_confirm(*args, **kwargs):
        os.rename(palace, str(tmp_path / "retired"))
        _seed_poisoned_max_seq_id(palace)  # a different palace now has the path
        return real_confirm(*args, **kwargs)

    monkeypatch.setattr("mempalace.migrate.confirm_destructive_action", replace_then_confirm)

    with pytest.raises(PalaceIdentityError):
        repair.repair_max_seq_id(palace, assume_yes=True)

    with sqlite3.connect(os.path.join(palace, "chroma.sqlite3")) as conn:
        rows = dict(conn.execute("SELECT segment_id, seq_id FROM max_seq_id"))
    assert rows == seg["poisoned_values"]  # the replacement was not touched
    assert not [n for n in os.listdir(palace) if "max-seq-id-backup-" in n]


def test_prune_reads_its_queue_from_the_locked_directory(tmp_path, monkeypatch):
    link, first, second = _symlinked_palaces(tmp_path)
    (first / "corrupt_ids.txt").write_text("a-1\na-2\n")
    (second / "corrupt_ids.txt").write_text("b-1\n")
    collection = MagicMock()
    collection.count.return_value = 2
    backend = MagicMock()
    backend.get_collection.return_value = collection
    monkeypatch.setattr(repair, "ChromaBackend", MagicMock(return_value=backend))

    repair.prune_corrupt(palace_path=str(link), confirm=True)

    (opened_on, _), _ = backend.get_collection.call_args
    assert isinstance(opened_on, PalaceIdentity)
    assert opened_on.path == os.path.realpath(first)
    deleted = [call.kwargs["ids"] for call in collection.delete.call_args_list]
    assert deleted == [["a-1", "a-2"]]


def test_prune_refuses_a_queue_that_changed_before_the_lock(tmp_path, monkeypatch, capsys):
    link, first, second = _symlinked_palaces(tmp_path)
    (first / "corrupt_ids.txt").write_text("a-1\n")
    (second / "corrupt_ids.txt").write_text("b-1\nb-2\n")
    backend = MagicMock()
    monkeypatch.setattr(repair, "ChromaBackend", MagicMock(return_value=backend))
    real_writer = palace_module.exclusive_palace_writer

    @contextmanager
    def writer_after_the_link_moved(palace_path, **kwargs):
        _retarget(link, second)  # the queue was read from A; the lock is taken on B
        with real_writer(palace_path, **kwargs) as identity:
            yield identity

    monkeypatch.setattr(palace_module, "exclusive_palace_writer", writer_after_the_link_moved)

    repair.prune_corrupt(palace_path=str(link), confirm=True)

    backend.get_collection.assert_not_called()
    assert "changed under the lock" in capsys.readouterr().out


def _replace_palace(palace, tmp_path):
    os.rename(palace, str(tmp_path / "retired"))
    os.makedirs(palace)  # another directory, with nothing of the run in it, takes the path


def _replay_with_replacement(tmp_path, monkeypatch, *, during, artifact_dir=None):
    palace = str(tmp_path / "palace")
    _seed_sqlite_replay_palace(palace)
    backend = MagicMock()
    monkeypatch.setattr(repair, "ChromaBackend", MagicMock(return_value=backend))
    real_confirm = __import__("mempalace.migrate", fromlist=["x"]).confirm_destructive_action

    if during == "confirmation":

        def replace_then_confirm(*args, **kwargs):
            _replace_palace(palace, tmp_path)
            return real_confirm(*args, **kwargs)

        monkeypatch.setattr("mempalace.migrate.confirm_destructive_action", replace_then_confirm)
    else:
        monkeypatch.setattr(
            repair, "_close_chroma_handles", lambda path: _replace_palace(palace, tmp_path)
        )

    result = repair.repair_sqlite_replay(palace, assume_yes=True, artifact_dir=artifact_dir)
    return palace, backend, result


@pytest.mark.parametrize(
    "during, reason",
    [("confirmation", "snapshot-failed"), ("snapshot", "delete-failed")],
)
def test_replay_writes_no_artifacts_into_a_replacement_palace(
    tmp_path, monkeypatch, during, reason
):
    palace, backend, result = _replay_with_replacement(tmp_path, monkeypatch, during=during)

    assert result["status"] == "failed"
    assert result["reason"] == reason
    assert "palace identity refused" in result["error"]
    assert result["events"][-1]["event"] == "failed"  # still reported in the result
    assert result["result_json"] is None
    assert result["events_log"] is None
    assert os.listdir(palace) == []  # the replacement got no artifacts or snapshot
    backend.delete_collection.assert_not_called()


def test_replay_still_writes_an_outside_artifact_dir_when_the_palace_is_replaced(
    tmp_path, monkeypatch
):
    artifact_dir = tmp_path / "artifacts"
    palace, _backend, result = _replay_with_replacement(
        tmp_path, monkeypatch, during="confirmation", artifact_dir=str(artifact_dir)
    )

    assert result["reason"] == "snapshot-failed"
    assert os.listdir(palace) == []
    with open(result["result_json"], encoding="utf-8") as f:
        assert '"snapshot-failed"' in f.read()
    with open(result["events_log"], encoding="utf-8") as f:
        assert f.read().splitlines()[-1].count('"failed"') == 1


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
def test_replay_writes_no_artifacts_through_a_symlink_into_the_replacement(tmp_path, monkeypatch):
    alias = tmp_path / "alias"
    os.symlink(str(tmp_path / "palace"), str(alias))  # dangling until the palace is seeded
    palace, _backend, result = _replay_with_replacement(
        tmp_path, monkeypatch, during="confirmation", artifact_dir=str(alias / "run")
    )

    assert result["reason"] == "snapshot-failed"
    assert result["result_json"] is None
    assert result["events_log"] is None
    assert os.listdir(palace) == []  # nothing reached the replacement through the alias
