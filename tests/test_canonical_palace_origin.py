"""A collection keeps the canonical palace it was opened on; add_drawer locks and writes that one.

The origin is resolved once, at open. A relative path followed by a chdir, or a symlink or
junction retargeted after open, must not move the lock or the write to a different palace.
"""

import os
import subprocess

import pytest
from test_offline_writers_lock import _snapshot

from mempalace.backends.chroma import ChromaBackend
from mempalace.miner import add_drawer


@pytest.fixture
def backend():
    chroma = ChromaBackend()
    yield chroma
    chroma.close()


@pytest.fixture
def locked_paths(monkeypatch):
    """Record every palace path add_drawer hands to the write lock."""
    import mempalace.palace as palace_module

    seen = []
    real_writer = palace_module.exclusive_palace_writer

    def recording_writer(palace_path, *, operation):
        seen.append(os.path.normcase(os.path.realpath(palace_path)))
        return real_writer(palace_path, operation=operation)

    monkeypatch.setattr(palace_module, "exclusive_palace_writer", recording_writer)
    return seen


def _drawer(collection, **kwargs):
    return add_drawer(collection, "w", "r", "content", "src.md", 0, "agent", **kwargs)


def _make_dir_link(link, target):
    """Symlink, or a junction on Windows hosts that cannot symlink. None when neither works."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return "symlink"
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        if result.returncode == 0 and os.path.isdir(link):
            return "junction"
    return None


def _remove_dir_link(link):
    if os.name == "nt":
        os.rmdir(link)  # removes a junction or directory symlink without touching the target
    else:
        os.unlink(link)


def test_origin_is_canonical_and_keeps_the_callers_spelling(backend, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "palace").mkdir()

    collection = backend.get_collection("palace", "mempalace_drawers", create=True)

    assert collection._origin.palace_path == os.path.realpath(tmp_path / "palace")
    assert os.path.isabs(collection._origin.palace_path)
    assert collection._origin.requested_path == "palace"


def test_relative_open_then_chdir_still_locks_and_writes_the_original_palace(
    backend, tmp_path, monkeypatch, locked_paths
):
    original = tmp_path / "palace"
    original.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(tmp_path)
    collection = backend.get_collection(
        "palace", "mempalace_drawers", create=True
    )  # relative spelling
    monkeypatch.chdir(elsewhere)

    assert _drawer(collection) is True

    assert locked_paths == [os.path.normcase(os.path.realpath(original))]
    assert collection.count() == 1  # written through the handle opened on the original palace
    assert os.listdir(elsewhere) == []  # nothing was created under the new working directory
    assert not (elsewhere / "palace").exists()


def test_retargeting_a_link_after_open_does_not_move_the_lock_or_the_write(
    backend, tmp_path, locked_paths
):
    palace_a, palace_b = tmp_path / "palace_a", tmp_path / "palace_b"
    palace_a.mkdir()
    palace_b.mkdir()
    link = tmp_path / "link"
    if _make_dir_link(link, palace_a) is None:
        pytest.skip("this host can create neither a directory symlink nor a junction")
    try:
        collection = backend.get_collection(
            str(link), "mempalace_drawers", create=True
        )  # opened through the link
        backend.get_collection(
            str(palace_b), "mempalace_drawers", create=True
        )  # palace B exists and is a real palace
        _remove_dir_link(link)
        assert _make_dir_link(link, palace_b) is not None  # the link now points at palace B
        before_b = _snapshot(palace_b)

        assert _drawer(collection) is True

        assert locked_paths == [os.path.normcase(os.path.realpath(palace_a))]
        assert collection.count() == 1  # the drawer is in palace A
        assert backend.get_collection(str(palace_a), "mempalace_drawers").count() == 1
        assert _snapshot(palace_b) == before_b  # palace B was not touched
    finally:
        if os.path.lexists(link):
            _remove_dir_link(link)
