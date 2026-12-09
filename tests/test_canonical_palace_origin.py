"""A collection keeps the verified palace identity it was opened on; add_drawer locks and writes it.

The palace path is resolved once, at open, into one identity that the client lookup, a reopen
and the write lock all carry. A relative path followed by a chdir, or a symlink or junction
retargeted after open, must not move the lock or the write to a different palace, and a
directory that no longer verifies as the one opened is refused, never rebound.
"""

import os
import subprocess
from unittest.mock import MagicMock

import pytest
from test_offline_writers_lock import _lock_is_held_by_someone, _snapshot

from mempalace.backends.chroma import ChromaBackend
from mempalace.miner import add_drawer
from mempalace.palace import exclusive_palace_writer, mine_palace_lock
from mempalace.palace_identity import PalaceIdentityError, capture_palace_identity, palace_key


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

    def recording_writer(palace, *, operation):
        # add_drawer hands the writer the verified identity; its key is what locks are named by.
        seen.append(getattr(palace, "key", None) or os.path.normcase(os.path.realpath(palace)))
        return real_writer(palace, operation=operation)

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


# ---------------------------------------------------------------------------
# One verified identity, carried through open, client lookup, reopen and lock
# ---------------------------------------------------------------------------


def _swap_directory_for_link(palace, target, release=None):
    """Move ``palace`` aside and put a link to ``target`` where it was. Returns the moved path.

    This is a retarget of the very path a palace was opened on: the stored canonical path
    now resolves to ``target``. Windows refuses to rename a directory while a database file
    inside it is open, so ``release`` (drop the live clients) is tried before giving up.
    Skips when the directory still cannot be renamed or no directory link can be created.
    """
    moved = palace.with_name(palace.name + "_moved")
    try:
        os.rename(palace, moved)
    except OSError:
        try:
            if release is None:
                raise
            release()
            os.rename(palace, moved)
        except OSError as exc:
            pytest.skip(f"this host cannot rename a palace directory that is open: {exc}")
    if _make_dir_link(palace, target) is None:
        os.rename(moved, palace)
        pytest.skip("this host can create neither a directory symlink nor a junction")
    return moved


def _restore(palace, moved):
    if os.path.lexists(palace):
        _remove_dir_link(palace)
    if os.path.lexists(moved):
        os.rename(moved, palace)


def _fake_collection_on(palace):
    """A collection whose origin carries a real captured identity; upsert records any write."""
    collection = MagicMock(spec=["upsert", "_origin"])
    collection._origin.identity = capture_palace_identity(palace)
    return collection


def _two_palaces(tmp_path):
    palace_a, palace_b = tmp_path / "palace_a", tmp_path / "palace_b"
    for palace in (palace_a, palace_b):
        palace.mkdir()
        (palace / "chroma.sqlite3").write_bytes(palace.name.encode())
    return palace_a, palace_b


def test_the_identity_is_captured_once_and_carried_on_the_origin(backend, tmp_path):
    palace = tmp_path / "palace"

    collection = backend.get_collection(str(palace), "mempalace_drawers", create=True)

    identity = collection._origin.identity
    assert identity.path == os.path.realpath(palace)
    assert identity.key == palace_key(palace) == os.path.normcase(identity.path)
    assert list(backend._clients) == [identity.key]  # the cache keys on the same identity
    assert list(backend._handles) == [identity.key]
    assert identity.verify() is identity


def test_write_refuses_when_the_opened_path_now_resolves_to_another_palace(tmp_path, locked_paths):
    palace_a, palace_b = _two_palaces(tmp_path)
    collection = _fake_collection_on(palace_a)
    moved = _swap_directory_for_link(palace_a, palace_b)  # palace_a is now a link to palace_b
    try:
        before = (_snapshot(moved), _snapshot(palace_b))

        with pytest.raises(PalaceIdentityError, match="no longer resolves to the directory"):
            _drawer(collection)

        collection.upsert.assert_not_called()
        assert locked_paths == []  # refused before any lock was taken
        assert (_snapshot(moved), _snapshot(palace_b)) == before  # neither palace was written
    finally:
        _restore(palace_a, moved)


def test_write_refuses_when_the_opened_path_is_replaced_by_another_directory(tmp_path):
    palace_a, _palace_b = _two_palaces(tmp_path)
    collection = _fake_collection_on(palace_a)
    moved = palace_a.with_name("palace_a_moved")
    os.rename(palace_a, moved)
    palace_a.mkdir()  # a different directory under the same name (a different file identity)
    (palace_a / "chroma.sqlite3").write_bytes(b"impostor")
    before = (_snapshot(moved), _snapshot(palace_a))

    with pytest.raises(PalaceIdentityError, match="no longer the same directory"):
        _drawer(collection)

    collection.upsert.assert_not_called()
    assert (_snapshot(moved), _snapshot(palace_a)) == before


def test_the_write_lock_verifies_the_identity_and_never_resolves_the_path_again(tmp_path):
    palace_a, palace_b = _two_palaces(tmp_path)
    identity = capture_palace_identity(palace_a)
    moved = _swap_directory_for_link(palace_a, palace_b)
    try:
        with pytest.raises(PalaceIdentityError, match="palace identity refused"):
            with mine_palace_lock(identity):
                pytest.fail("the lock was granted for a directory that moved")
        with pytest.raises(PalaceIdentityError, match="palace identity refused"):
            with exclusive_palace_writer(identity, operation="test"):
                pytest.fail("the writer scope was granted for a directory that moved")
    finally:
        _restore(palace_a, moved)
    assert _lock_is_held_by_someone(palace_a) is False  # neither refusal left the lock held


def test_client_lookup_refuses_a_moved_identity_and_opens_nothing(backend, tmp_path, monkeypatch):
    import mempalace.backends.chroma as chroma_module

    palace_a, palace_b = _two_palaces(tmp_path)
    identity = capture_palace_identity(palace_a)
    monkeypatch.setattr(
        chroma_module.chromadb,
        "PersistentClient",
        lambda **_kw: pytest.fail("a client was opened on a directory that moved"),
    )
    moved = _swap_directory_for_link(palace_a, palace_b)
    try:
        before = _snapshot(palace_b)

        with pytest.raises(PalaceIdentityError, match="palace identity refused"):
            backend._client(identity)

        assert backend._clients == {}
        assert _snapshot(palace_b) == before
    finally:
        _restore(palace_a, moved)


def _open_real_collection_then_swap(backend, tmp_path):
    """Open a real collection on palace A, then retarget the path it was opened on to palace B."""
    palace_a, palace_b = tmp_path / "palace_a", tmp_path / "palace_b"
    palace_b.mkdir()
    collection = backend.get_collection(str(palace_a), "mempalace_drawers", create=True)
    backend.get_collection(str(palace_b), "mempalace_drawers", create=True)
    identity = collection._origin.identity
    moved = _swap_directory_for_link(palace_a, palace_b, release=backend.reset)
    return collection, identity, palace_a, palace_b, moved


def test_real_collection_write_refuses_after_the_opened_path_is_retargeted(
    backend, tmp_path, monkeypatch
):
    collection, _identity, palace_a, palace_b, moved = _open_real_collection_then_swap(
        backend, tmp_path
    )
    writes = []
    monkeypatch.setattr(collection, "upsert", lambda **kwargs: writes.append(kwargs))
    try:
        before = (_snapshot(moved), _snapshot(palace_b))

        with pytest.raises(PalaceIdentityError, match="no longer resolves to the directory"):
            _drawer(collection)

        assert writes == []  # nothing reached either palace
        assert (_snapshot(moved), _snapshot(palace_b)) == before
    finally:
        _restore(palace_a, moved)


def test_reopen_refuses_after_the_opened_path_is_retargeted(backend, tmp_path):
    collection, identity, palace_a, palace_b, moved = _open_real_collection_then_swap(
        backend, tmp_path
    )
    try:
        cached = dict(backend._clients)
        before = (_snapshot(moved), _snapshot(palace_b))

        with pytest.raises(PalaceIdentityError, match="palace identity refused"):
            collection._reopen_palace_view()  # the handle's own recovery path
        with pytest.raises(PalaceIdentityError, match="palace identity refused"):
            backend.reopen_palace_view(identity)

        assert backend._clients == cached  # nothing was closed, rebound or newly opened
        assert (_snapshot(moved), _snapshot(palace_b)) == before
    finally:
        _restore(palace_a, moved)


@pytest.mark.skipif(
    os.path.normcase("A") == "A",
    reason="case-sensitive path semantics: casing is part of the identity here",
)
def test_both_casings_of_a_not_yet_existing_palace_map_to_one_identity_key(backend, tmp_path):
    lower = tmp_path / "newpalace"
    upper = str(tmp_path / "NEWPALACE")
    assert not lower.exists()
    assert palace_key(lower) == palace_key(upper)  # even before the directory exists

    first = backend.get_collection(str(lower), "mempalace_drawers", create=True)
    second = backend.get_collection(upper, "mempalace_drawers", create=True)

    assert first._origin.identity.key == second._origin.identity.key == palace_key(upper)
    assert list(backend._clients) == [first._origin.identity.key]  # one cache entry
    assert list(backend._handles) == [first._origin.identity.key]  # one handle registry entry
    assert _drawer(first, palace_path=upper) is True  # the cross-check agrees on the casing
    assert second.count() == 1
