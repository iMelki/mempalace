"""Offline writers take the palace write lock, or refuse and write nothing while it is held.

Each case holds the per-palace lock the miner and the MCP write tools use, runs one offline
writer against a mocked backend, and asserts the writer is refused before any write.
"""

import contextlib
from argparse import Namespace
from unittest.mock import MagicMock, patch

import pytest

from mempalace import cli, dedup, repair
from mempalace.miner import add_drawer
from mempalace.palace import MineAlreadyRunning, PalaceWriteLocked, mine_palace_lock


@pytest.fixture
def held_palace(tmp_path):
    """A palace directory whose write lock is held by someone else for the whole test."""
    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").write_bytes(b"fake")
    with mine_palace_lock(str(palace)):
        yield palace


def _mock_backend(backend_cls, collection):
    # Extraction loops end on an empty page, so an unguarded writer fails the test instead of hanging.
    if not isinstance(collection.get.return_value, dict):
        collection.get.return_value = {"ids": [], "documents": [], "metadatas": []}
    backend = MagicMock()
    backend.get_collection.return_value = collection
    backend.get_or_create_collection.return_value = collection
    backend_cls.return_value = backend
    return backend


def _assert_nothing_written(backend, *collections):
    backend.delete_collection.assert_not_called()
    backend.create_collection.assert_not_called()
    for collection in collections:
        collection.delete.assert_not_called()
        collection.upsert.assert_not_called()
        collection.add.assert_not_called()


@patch("mempalace.repair.ChromaBackend")
def test_prune_refuses_while_the_palace_lock_is_held(backend_cls, held_palace):
    (held_palace / "corrupt_ids.txt").write_text("bad1\nbad2\n")
    collection = MagicMock()
    backend = _mock_backend(backend_cls, collection)

    with pytest.raises(MineAlreadyRunning):
        repair.prune_corrupt(palace_path=str(held_palace), confirm=True)

    _assert_nothing_written(backend, collection)


@patch("mempalace.repair.shutil")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_refuses_while_the_palace_lock_is_held(backend_cls, shutil_mock, held_palace):
    collection = MagicMock()
    collection.count.return_value = 1
    backend = _mock_backend(backend_cls, collection)

    with pytest.raises(MineAlreadyRunning):
        repair.rebuild_index(palace_path=str(held_palace))

    _assert_nothing_written(backend, collection)
    shutil_mock.copy2.assert_not_called()


@patch("mempalace.repair.shutil")
@patch("mempalace.repair.ChromaBackend")
def test_sqlite_replay_refuses_while_the_palace_lock_is_held(backend_cls, shutil_mock, held_palace):
    backend = _mock_backend(backend_cls, MagicMock())

    with pytest.raises(MineAlreadyRunning):
        repair.repair_sqlite_replay(str(held_palace), assume_yes=True)

    backend_cls.assert_not_called()
    _assert_nothing_written(backend)
    shutil_mock.copy2.assert_not_called()


@patch("mempalace.dedup.ChromaBackend")
def test_dedup_apply_refuses_while_the_palace_lock_is_held(backend_cls, held_palace):
    collection = MagicMock()
    backend = _mock_backend(backend_cls, collection)

    with pytest.raises(MineAlreadyRunning):
        dedup.dedup_palace(palace_path=str(held_palace), dry_run=False)

    backend_cls.assert_not_called()
    _assert_nothing_written(backend, collection)


@patch("mempalace.dedup.ChromaBackend")
def test_same_filename_dedup_apply_refuses_while_the_palace_lock_is_held(backend_cls, held_palace):
    collection = MagicMock()
    backend = _mock_backend(backend_cls, collection)

    with pytest.raises(MineAlreadyRunning):
        dedup.apply_same_filename_dedup(palace_path=str(held_palace), dry_run=False)

    backend_cls.assert_not_called()
    _assert_nothing_written(backend, collection)


@patch("mempalace.dedup.ChromaBackend")
def test_dedup_dry_run_does_not_need_the_lock(backend_cls, held_palace):
    collection = MagicMock()
    collection.count.return_value = 0
    collection.get.return_value = {"ids": [], "metadatas": []}
    _mock_backend(backend_cls, collection)

    with contextlib.suppress(Exception):  # the dry run may stop early on an empty mock palace
        dedup.dedup_palace(palace_path=str(held_palace), dry_run=True)

    backend_cls.assert_called()  # it got past the lock check and opened the palace


@patch("mempalace.migrate.confirm_destructive_action", return_value=True)
@patch("mempalace.backends.chroma.ChromaBackend")
def test_cli_repair_rebuild_refuses_before_extracting_or_deleting(
    backend_cls, _confirm, held_palace
):
    collection = MagicMock()
    collection.count.return_value = 2
    backend = _mock_backend(backend_cls, collection)
    args = Namespace(palace=str(held_palace), mode="legacy", yes=True)

    with pytest.raises(PalaceWriteLocked, match="repair refused"):
        cli.cmd_repair(args)

    collection.get.assert_not_called()
    _assert_nothing_written(backend, collection)


@patch("mempalace.backends.chroma.ChromaBackend")
def test_cli_compress_refuses_before_storing_closets(backend_cls, held_palace):
    drawers = MagicMock()
    drawers.get.return_value = {
        "ids": ["d1"],
        "documents": ["The team decided to use a local vector store for the memory index."],
        "metadatas": [{"wing": "w", "room": "r", "source_file": "notes.md"}],
    }
    backend = _mock_backend(backend_cls, drawers)
    args = Namespace(palace=str(held_palace), config=None, wing=None, dry_run=False)

    with pytest.raises(PalaceWriteLocked, match="compress refused"):
        cli.cmd_compress(args)

    _assert_nothing_written(backend, drawers)


def test_cli_main_turns_the_refusal_into_a_clean_exit(held_palace, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["mempalace", "--palace", str(held_palace), "compress"])
    monkeypatch.setattr(
        cli,
        "cmd_compress",
        lambda args: (_ for _ in ()).throw(PalaceWriteLocked("compress refused: test")),
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 75
    assert "compress refused" in capsys.readouterr().err


def test_add_drawer_refuses_while_the_palace_lock_is_held(held_palace):
    collection = MagicMock()
    collection._origin.palace_path = str(held_palace)

    with pytest.raises(MineAlreadyRunning):
        add_drawer(collection, "w", "r", "content", str(held_palace / "src.md"), 0, "agent")

    collection.upsert.assert_not_called()


def test_add_drawer_without_a_known_palace_still_writes():
    collection = MagicMock(spec=["upsert"])

    assert add_drawer(collection, "w", "r", "content", "src.md", 0, "agent") is True

    collection.upsert.assert_called_once()
