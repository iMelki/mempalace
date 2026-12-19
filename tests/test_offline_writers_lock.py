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
from mempalace.palace import (
    PalaceWriteLocked,
    exit_75_when_write_locked,
    mine_palace_lock,
)
from mempalace.palace_identity import PalaceIdentityError, capture_palace_identity


@pytest.fixture
def held_palace(tmp_path):
    """A palace directory whose write lock is held by someone else for the whole test."""
    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").write_bytes(b"fake")
    with mine_palace_lock(str(palace)):
        yield palace


@pytest.fixture
def free_palace(tmp_path):
    """A palace directory nobody holds the write lock for."""
    palace = tmp_path / "free_palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").write_bytes(b"fake")
    return palace


def _lock_is_held_by_someone(palace):
    """True when another writer (here: a probe process) cannot take the palace write lock.

    Adapted for the upstream merge: ``mine_palace_lock`` is re-entrant within one process,
    so the probe runs in a child process, the way a competing writer would.
    """
    import subprocess
    import sys

    probe = (
        "import sys\n"
        "from mempalace.palace import MineAlreadyRunning, mine_palace_lock\n"
        "try:\n"
        "    with mine_palace_lock(sys.argv[1]):\n"
        "        pass\n"
        "except MineAlreadyRunning:\n"
        "    sys.exit(3)\n"
    )
    result = subprocess.run([sys.executable, "-c", probe, str(palace)], check=False)
    assert result.returncode in (0, 3), result
    return result.returncode == 3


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

    with pytest.raises(PalaceWriteLocked):
        repair.prune_corrupt(palace_path=str(held_palace), confirm=True)

    _assert_nothing_written(backend, collection)


@patch("mempalace.repair.shutil")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_refuses_while_the_palace_lock_is_held(backend_cls, shutil_mock, held_palace):
    collection = MagicMock()
    collection.count.return_value = 1
    backend = _mock_backend(backend_cls, collection)

    with pytest.raises(PalaceWriteLocked):
        repair.rebuild_index(palace_path=str(held_palace))

    _assert_nothing_written(backend, collection)
    shutil_mock.copy2.assert_not_called()


@patch("mempalace.repair.shutil")
@patch("mempalace.repair.ChromaBackend")
def test_sqlite_replay_refuses_while_the_palace_lock_is_held(backend_cls, shutil_mock, held_palace):
    backend = _mock_backend(backend_cls, MagicMock())

    with pytest.raises(PalaceWriteLocked):
        repair.repair_sqlite_replay(str(held_palace), assume_yes=True)

    backend_cls.assert_not_called()
    _assert_nothing_written(backend)
    shutil_mock.copy2.assert_not_called()


@patch("mempalace.dedup.ChromaBackend")
def test_dedup_apply_refuses_while_the_palace_lock_is_held(backend_cls, held_palace):
    collection = MagicMock()
    backend = _mock_backend(backend_cls, collection)

    with pytest.raises(PalaceWriteLocked):
        dedup.dedup_palace(palace_path=str(held_palace), dry_run=False)

    backend_cls.assert_not_called()
    _assert_nothing_written(backend, collection)


@patch("mempalace.dedup.ChromaBackend")
def test_same_filename_dedup_apply_refuses_while_the_palace_lock_is_held(backend_cls, held_palace):
    collection = MagicMock()
    backend = _mock_backend(backend_cls, collection)

    with pytest.raises(PalaceWriteLocked):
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


@pytest.fixture
def _no_sqlite_preflight(monkeypatch):
    """The fake ``chroma.sqlite3`` is not a database; upstream's repair preflight
    (quick_check + poisoned max_seq_id scan) would stop the rebuild before the lock
    contract under test is reached."""
    monkeypatch.setattr("mempalace.repair.sqlite_integrity_errors", lambda *a, **k: [])
    monkeypatch.setattr("mempalace.repair.resolve_repair_preflight_errors", lambda *a, **k: [])
    monkeypatch.setattr(
        "mempalace.repair.maybe_repair_poisoned_max_seq_id_before_rebuild",
        lambda *a, **k: None,
    )


@patch("mempalace.migrate.confirm_destructive_action", return_value=True)
@patch("mempalace.backends.chroma.ChromaBackend")
def test_cli_repair_rebuild_refuses_before_extracting_or_deleting(
    backend_cls, _confirm, held_palace, _no_sqlite_preflight
):
    collection = MagicMock()
    collection.count.return_value = 2
    backend = _mock_backend(backend_cls, collection)
    args = Namespace(palace=str(held_palace), mode="legacy", yes=True)

    with pytest.raises(PalaceWriteLocked, match="repair refused"):
        cli.cmd_repair(args)

    collection.get.assert_not_called()
    _assert_nothing_written(backend, collection)


class _PagedDrawers:
    """A collection whose count is live and whose get() pages like Chroma's capped reads."""

    PAGE = 2

    def __init__(self, ids):
        self.ids = list(ids)

    def count(self):
        return len(self.ids)

    def get(self, limit=None, offset=0, include=None, **_kwargs):
        page = self.ids[offset : offset + min(limit or self.PAGE, self.PAGE)]
        return {
            "ids": page,
            "documents": [f"doc {i}" for i in page],
            "metadatas": [{} for _ in page],
        }


@patch("mempalace.repair.check_extraction_safety", return_value=None)
@patch("mempalace.migrate.confirm_destructive_action", return_value=True)
@patch("mempalace.backends.chroma.ChromaBackend")
def test_cli_repair_rebuilds_from_the_count_read_after_taking_the_lock(
    backend_cls, _confirm, _safety, free_palace, _no_sqlite_preflight
):
    """A writer adds a drawer just before the lock is granted: the count read before the lock is 2.

    The rebuild must open the palace and count only after the lock is held, so it extracts
    and re-files all 3 drawers instead of the 2 that a pre-lock count would have promised.
    """
    import mempalace.palace as palace_module

    drawers = _PagedDrawers(["d1", "d2"])
    created = {}

    def _create_recording_collection(_palace_path, name, *_a, **_kw):
        # The rebuild stages into a temp collection and then re-files the live one;
        # each must report the rows it actually received so the count checks pass.
        col = MagicMock()
        col.filed_ids = []

        def _record(**kwargs):
            col.filed_ids.extend(kwargs["ids"])

        col.add.side_effect = _record
        col.upsert.side_effect = _record
        col.count.side_effect = lambda: len(col.filed_ids)
        created[name] = col
        return col

    backend = _mock_backend(backend_cls, MagicMock())
    backend.get_collection.return_value = drawers
    backend.create_collection.side_effect = _create_recording_collection
    real_writer = palace_module.exclusive_palace_writer

    @contextlib.contextmanager
    def writer_lands_before_the_lock(palace_path, *, operation):
        drawers.ids.append("d3")  # a writer finished before the lock was granted
        with real_writer(palace_path, operation=operation) as locked:
            yield locked

    args = Namespace(palace=str(free_palace), mode="legacy", yes=True)
    with patch.object(palace_module, "exclusive_palace_writer", writer_lands_before_the_lock):
        cli.cmd_repair(args)

    live = [col for name, col in created.items() if not name.endswith("__repair_tmp")]
    assert len(live) == 1
    assert live[0].filed_ids == ["d1", "d2", "d3"]


@patch("mempalace.repair.ChromaBackend")
def test_offline_writer_holds_the_lock_during_the_write_and_releases_it(backend_cls, free_palace):
    (free_palace / "corrupt_ids.txt").write_text("bad1\n")
    collection = MagicMock()
    collection.count.return_value = 1
    seen_during_delete = []
    collection.delete.side_effect = lambda **_kw: seen_during_delete.append(
        _lock_is_held_by_someone(free_palace)
    )
    _mock_backend(backend_cls, collection)

    repair.prune_corrupt(palace_path=str(free_palace), confirm=True)

    assert seen_during_delete == [True]  # the write ran under the lock
    assert _lock_is_held_by_someone(free_palace) is False  # and it was released afterwards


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

    drawers.get.assert_not_called()  # refused before reading the drawers to compress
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
    collection._origin.identity = capture_palace_identity(held_palace)

    with pytest.raises(PalaceWriteLocked):
        add_drawer(collection, "w", "r", "content", str(held_palace / "src.md"), 0, "agent")

    collection.upsert.assert_not_called()


def test_add_drawer_refuses_a_collection_with_no_verified_palace():
    collection = MagicMock(spec=["upsert"])

    with pytest.raises(ValueError, match="add_drawer refused"):
        add_drawer(collection, "w", "r", "content", "src.md", 0, "agent")

    collection.upsert.assert_not_called()


def _collection_of(palace):
    collection = MagicMock(spec=["upsert", "_origin"])
    collection._origin.identity = capture_palace_identity(palace)
    return collection


def test_add_drawer_refuses_an_origin_that_is_no_longer_an_existing_directory(tmp_path):
    gone = tmp_path / "gone"
    gone.mkdir()
    collection = _collection_of(gone)
    gone.rmdir()

    with pytest.raises(PalaceIdentityError, match="can no longer be read"):
        add_drawer(collection, "w", "r", "content", "src.md", 0, "agent")

    collection.upsert.assert_not_called()


def test_add_drawer_refuses_a_collection_whose_origin_is_unknown(free_palace):
    collection = MagicMock(spec=["upsert", "_origin"])
    collection._origin = None

    with pytest.raises(ValueError, match="no verifiable palace origin"):
        add_drawer(
            collection, "w", "r", "content", "src.md", 0, "agent", palace_path=str(free_palace)
        )

    collection.upsert.assert_not_called()


def test_add_drawer_does_not_trust_palace_path_over_the_collection_origin(free_palace):
    """A palace_path alone must not stand in for an origin the collection does not have."""
    collection = MagicMock(spec=["upsert"])

    with pytest.raises(ValueError, match="no verifiable palace origin"):
        add_drawer(
            collection, "w", "r", "content", "src.md", 0, "agent", palace_path=str(free_palace)
        )

    collection.upsert.assert_not_called()


def test_add_drawer_writes_under_the_lock_of_the_collection_origin(free_palace):
    collection = _collection_of(free_palace)
    held_during_write = []
    collection.upsert.side_effect = lambda **_kw: held_during_write.append(
        _lock_is_held_by_someone(free_palace)
    )

    added = add_drawer(collection, "w", "r", "content", "src.md", 0, "agent")

    assert added is True
    assert held_during_write == [True]
    assert _lock_is_held_by_someone(free_palace) is False


def test_add_drawer_accepts_a_palace_path_that_resolves_to_the_same_palace(free_palace):
    collection = _collection_of(free_palace)
    same_palace_spelled_differently = str(free_palace / "." / ".." / free_palace.name)

    added = add_drawer(
        collection,
        "w",
        "r",
        "content",
        "src.md",
        0,
        "agent",
        palace_path=same_palace_spelled_differently,
    )

    assert added is True
    collection.upsert.assert_called_once()


def test_add_drawer_with_a_mismatched_palace_path_writes_nothing_to_either_palace(tmp_path):
    from mempalace.palace import get_collection

    palace_a, palace_b = tmp_path / "palace_a", tmp_path / "palace_b"
    palace_a.mkdir()
    palace_b.mkdir()
    collection_a = get_collection(str(palace_a))  # real backend: its origin is palace A
    get_collection(str(palace_b))
    before = (_snapshot(palace_a), _snapshot(palace_b))

    with pytest.raises(ValueError, match="palace_path does not match"):
        add_drawer(
            collection_a, "w", "r", "content", "src.md", 0, "agent", palace_path=str(palace_b)
        )

    assert (_snapshot(palace_a), _snapshot(palace_b)) == before  # no file changed in either
    assert collection_a.count() == 0  # and nothing was written


def test_add_drawer_with_a_matching_palace_path_writes_one_drawer(tmp_path):
    from mempalace.palace import get_collection

    palace = tmp_path / "palace"
    palace.mkdir()
    collection = get_collection(str(palace))

    added = add_drawer(
        collection, "w", "r", "content", "src.md", 0, "agent", palace_path=str(palace)
    )

    assert added is True
    assert collection.count() == 1


@patch("mempalace.repair.ChromaBackend")
def test_max_seq_id_repair_refuses_before_planning_or_backing_up(backend_cls, held_palace):
    backend = _mock_backend(backend_cls, MagicMock())

    with (
        patch("mempalace.repair._detect_poisoned_max_seq_ids") as detect,
        patch("mempalace.repair.shutil") as shutil_mock,
    ):
        with pytest.raises(PalaceWriteLocked, match="max-seq-id refused"):
            repair.repair_max_seq_id(str(held_palace), assume_yes=True)

    detect.assert_not_called()  # refused before the plan reads the SQLite file
    shutil_mock.copy2.assert_not_called()  # and before the backup copy
    _assert_nothing_written(backend)


def test_max_seq_id_dry_run_does_not_need_the_lock(held_palace):
    with patch("mempalace.repair._detect_poisoned_max_seq_ids", return_value=[]) as detect:
        result = repair.repair_max_seq_id(str(held_palace), dry_run=True)

    detect.assert_called_once()  # the dry run got past the lock and read the plan
    assert result["aborted"] is False


def test_exit_75_helper_maps_the_refusal_and_lets_other_errors_through(capsys):
    with pytest.raises(SystemExit) as exit_info:
        with exit_75_when_write_locked():
            raise PalaceWriteLocked("dedup refused: test")
    assert exit_info.value.code == 75
    assert "dedup refused" in capsys.readouterr().err

    with pytest.raises(KeyError):
        with exit_75_when_write_locked():
            raise KeyError("not a lock problem")


@pytest.mark.parametrize(
    ("module", "argv"),
    [
        ("mempalace.repair", ["prune", "--confirm"]),
        ("mempalace.dedup", ["--apply"]),
        ("mempalace.dedup", ["--same-filename-cleanup", "--apply-same-filename"]),
    ],
)
def test_standalone_entry_points_exit_75_when_the_palace_is_locked(
    module, argv, held_palace, monkeypatch
):
    import runpy

    (held_palace / "corrupt_ids.txt").write_text("bad1\n")
    monkeypatch.setattr("sys.argv", [module, "--palace", str(held_palace), *argv])

    with pytest.raises(SystemExit) as exit_info:
        runpy.run_module(module, run_name="__main__")

    assert exit_info.value.code == 75


# --- real backend, no mocks: a held lock keeps every offline writer from touching the palace ---


@pytest.fixture
def real_palace_held(tmp_path):
    """A small real Chroma palace (real backend) whose write lock is held for the test."""
    from mempalace.backends.chroma import ChromaBackend

    palace = tmp_path / "real_palace"
    palace.mkdir()
    backend = ChromaBackend()
    col = backend.create_collection(str(palace), "mempalace_drawers")
    meta = {"wing": "w", "room": "r", "source_file": "a.md"}
    col.add(documents=["alpha beta", "gamma delta"], ids=["a", "b"], metadatas=[meta, dict(meta)])
    (palace / "corrupt_ids.txt").write_text("a\n")
    del col
    backend.close()
    with mine_palace_lock(str(palace)):
        yield palace


def _snapshot(palace):
    import hashlib
    import os

    state = {}
    for root, _dirs, names in os.walk(palace):
        for name in names:
            path = os.path.join(root, name)
            info = os.stat(path)
            with open(path, "rb") as handle:
                digest = hashlib.sha256(handle.read()).hexdigest()
            state[os.path.relpath(path, palace)] = (digest, info.st_size, info.st_mtime_ns)
    return state


def _writer_calls(palace):
    path = str(palace)
    ns = lambda **kw: Namespace(palace=path, yes=True, **kw)  # noqa: E731
    return {
        "repair-legacy": lambda: cli.cmd_repair(ns(mode="legacy")),
        "repair-max-seq-id": lambda: cli.cmd_repair(
            ns(mode="max-seq-id", segment=None, from_sidecar=None, backup=True, dry_run=False)
        ),
        "repair-sqlite-replay": lambda: cli.cmd_repair(ns(mode="sqlite-replay")),
        "compress": lambda: cli.cmd_compress(
            Namespace(palace=path, config=None, wing=None, dry_run=False)
        ),
        "prune": lambda: repair.prune_corrupt(palace_path=path, confirm=True),
        "rebuild": lambda: repair.rebuild_index(palace_path=path),
        "dedup": lambda: dedup.dedup_palace(palace_path=path, dry_run=False),
        "dedup-same-filename": lambda: dedup.apply_same_filename_dedup(
            palace_path=path, dry_run=False
        ),
        "compress-dry-run": lambda: cli.cmd_compress(
            Namespace(palace=path, config=None, wing=None, dry_run=True)
        ),
        "add_drawer": lambda: add_drawer(
            _collection_of(palace), "w", "r", "content", "src.md", 0, "agent"
        ),
    }


@pytest.mark.parametrize(
    "writer",
    [
        "repair-legacy",
        "repair-max-seq-id",
        "repair-sqlite-replay",
        "compress",
        "compress-dry-run",
        "prune",
        "rebuild",
        "dedup",
        "dedup-same-filename",
        "add_drawer",
    ],
)
def test_real_backend_writer_is_refused_without_opening_or_changing_the_palace(
    writer, real_palace_held, monkeypatch
):
    import chromadb

    from mempalace.backends.chroma import ChromaBackend

    opened = []
    for name in (
        "get_collection",
        "get_or_create_collection",
        "create_collection",
        "delete_collection",
    ):
        original = getattr(ChromaBackend, name)

        def spy(self, *args, _name=name, _original=original, **kwargs):
            opened.append(_name)
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(ChromaBackend, name, spy)
    real_client = chromadb.PersistentClient

    def client_spy(*args, **kwargs):
        opened.append("PersistentClient")
        return real_client(*args, **kwargs)

    monkeypatch.setattr(chromadb, "PersistentClient", client_spy)
    before = _snapshot(real_palace_held)

    with pytest.raises(PalaceWriteLocked):
        _writer_calls(real_palace_held)[writer]()

    assert opened == []  # refused before any open that could repair or quarantine files
    assert _snapshot(real_palace_held) == before  # hash, size and mtime of every file unchanged
