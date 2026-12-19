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
from mempalace.palace_identity import PalaceIdentityError, capture_palace_identity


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
        seen.append(getattr(palace, "key", None) or capture_palace_identity(palace).key)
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

    assert locked_paths == [_key_of(original)]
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

        assert locked_paths == [_key_of(palace_a)]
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


def _key_of(palace):
    return capture_palace_identity(palace).key


def test_the_identity_is_captured_once_and_carried_on_the_origin(backend, tmp_path):
    palace = tmp_path / "palace"

    collection = backend.get_collection(str(palace), "mempalace_drawers", create=True)

    identity = collection._origin.identity
    assert identity.path == os.path.realpath(palace)
    info = os.stat(palace)
    assert identity.key == (info.st_dev, info.st_ino)  # the directory's file identity
    assert list(backend._clients) == [identity.key]  # the cache keys on the same identity
    assert list(backend._handles) == [identity.key]
    assert identity.verify() is identity


def test_write_refuses_when_the_opened_path_now_resolves_to_another_palace(tmp_path, locked_paths):
    palace_a, palace_b = _two_palaces(tmp_path)
    collection = _fake_collection_on(palace_a)
    moved = _swap_directory_for_link(palace_a, palace_b)  # palace_a is now a link to palace_b
    try:
        before = (_snapshot(moved), _snapshot(palace_b))

        with pytest.raises(PalaceIdentityError, match="no longer the directory that was opened"):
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

    with pytest.raises(PalaceIdentityError, match="no longer the directory that was opened"):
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

        with pytest.raises(PalaceIdentityError, match="no longer the directory that was opened"):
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


def test_both_casings_of_a_not_yet_existing_palace_map_to_one_identity_key(backend, tmp_path):
    lower = tmp_path / "newpalace"
    upper = str(tmp_path / "NEWPALACE")
    assert not lower.exists()

    first = backend.get_collection(str(lower), "mempalace_drawers", create=True)
    if not os.path.isdir(upper):
        pytest.skip("this volume is case-sensitive: the other casing is a different directory")
    second = backend.get_collection(upper, "mempalace_drawers", create=True)

    assert first._origin.identity.key == second._origin.identity.key
    assert list(backend._clients) == [first._origin.identity.key]  # one cache entry
    assert list(backend._handles) == [first._origin.identity.key]  # one handle registry entry
    assert _drawer(first, palace_path=upper) is True  # the cross-check agrees on the casing
    assert second.count() == 1


# ---------------------------------------------------------------------------
# The key is the directory's file identity, not a path string
# ---------------------------------------------------------------------------


class _FakeClient:
    def __init__(self):
        self.closed = False

    def get_collection(self, name, **_kwargs):
        return _FakeCollection()

    def close(self):
        self.closed = True


class _FakeCollection:
    pass


@pytest.fixture
def fake_chroma(monkeypatch):
    """Replace ChromaDB with fakes that hold no files, so a palace directory can be replaced
    while a client is live (Windows refuses that with a real database open)."""
    import mempalace.backends.chroma as chroma_module

    clients = []

    def build(**_kwargs):
        clients.append(_FakeClient())
        return clients[-1]

    monkeypatch.setattr(chroma_module.chromadb, "PersistentClient", build)
    monkeypatch.setattr(ChromaBackend, "_prepare_palace_for_open", staticmethod(lambda _p: None))
    monkeypatch.setattr(
        ChromaBackend, "_resolve_embedding_function", staticmethod(lambda **_: None)
    )
    monkeypatch.setattr(chroma_module, "_pin_hnsw_threads", lambda _collection: None)
    return clients


def _fake_palace(path):
    path.mkdir()
    (path / "chroma.sqlite3").write_bytes(b"")  # a database file, so the stored client is kept
    return path


def test_replacing_the_directory_refuses_old_handles_and_isolates_the_new_open(
    backend, tmp_path, fake_chroma
):
    palace = _fake_palace(tmp_path / "palace")
    old = backend.get_collection(str(palace), "drawers")
    old_identity = old._origin.identity
    old_client = fake_chroma[0]
    old_view = old._collection
    os.rename(palace, tmp_path / "palace_replaced")  # the old directory goes away ...
    _fake_palace(palace)  # ... and another one takes its path

    new = backend.get_collection(str(palace), "drawers")  # a fresh open of the same path

    new_identity = new._origin.identity
    new_client = fake_chroma[1]
    assert new_identity.key != old_identity.key  # a different directory, a different key
    assert set(backend._clients) == {old_identity.key, new_identity.key}
    assert set(backend._handles) == {old_identity.key, new_identity.key}

    # The old handle is refused on every reopen route and is never rebound.
    with pytest.raises(PalaceIdentityError, match="no longer the directory that was opened"):
        old._reopen_palace_view()
    with pytest.raises(PalaceIdentityError, match="no longer the directory that was opened"):
        backend.reopen_palace_view(old_identity)
    assert old._collection is old_view
    assert not new_client.closed and not old_client.closed  # the refusals closed nothing

    # Reopening the new directory rebinds only its own handles and closes only its client.
    new_view = new._collection
    assert backend.reopen_palace_view(new_identity) is True
    assert new._collection is not new_view
    assert old._collection is old_view
    assert new_client.closed and not old_client.closed

    # A stale identity can only close the client opened for its own directory.
    reopened = backend._clients[new_identity.key]
    backend.close_palace(old_identity)
    assert old_client.closed
    assert backend._clients == {new_identity.key: reopened} and not reopened.closed


def test_every_spelling_of_one_directory_shares_one_key_and_one_client(
    backend, tmp_path, fake_chroma, monkeypatch
):
    palace = _fake_palace(tmp_path / "Palace")
    spellings = [
        str(palace),
        str(tmp_path / "Palace" / ".." / "Palace"),
        "Palace",  # relative to the working directory
    ]
    alias = tmp_path / "alias"
    if _make_dir_link(alias, palace) is not None:
        spellings.append(str(alias))  # a symlink or junction
    if os.path.isdir(str(tmp_path / "PALACE")):
        spellings.append(str(tmp_path / "PALACE"))  # a case-insensitive volume
    monkeypatch.chdir(tmp_path)
    try:
        collections = [backend.get_collection(spelling, "drawers") for spelling in spellings]

        keys = {collection._origin.identity.key for collection in collections}
        assert len(keys) == 1
        assert len(fake_chroma) == 1  # one client served every spelling
        assert list(backend._handles) == list(keys)
    finally:
        if os.path.lexists(alias):
            _remove_dir_link(alias)


def test_two_case_variant_directories_on_a_case_sensitive_volume_get_different_keys(
    backend, tmp_path, fake_chroma
):
    upper = tmp_path / "Palace"
    upper.mkdir()
    lower = tmp_path / "palace"
    try:
        lower.mkdir()
    except FileExistsError:
        pytest.skip("this volume is case-insensitive: it cannot host both directories")
    if len({entry for entry in os.listdir(tmp_path) if entry.lower() == "palace"}) != 2:
        pytest.skip("this volume is case-insensitive: it cannot host both directories")

    first = backend.get_collection(str(upper), "drawers")
    second = backend.get_collection(str(lower), "drawers")

    assert first._origin.identity.key != second._origin.identity.key
    assert len(fake_chroma) == 2  # each directory has its own client ...
    with mine_palace_lock(upper):  # ... and its own write lock
        with mine_palace_lock(lower):
            pass


def _stat_without_inode_for(monkeypatch, directory):
    """Make ``os.stat`` report st_ino == 0 for one directory, as FAT/exFAT and some mounts do."""
    real_stat = os.stat
    target = os.path.normcase(os.path.realpath(directory))

    def stat(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if isinstance(path, (str, os.PathLike)) and os.path.normcase(os.fspath(path)) == target:
            fields = list(info)
            fields[1] = 0  # st_ino
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(os, "stat", stat)


def test_a_directory_without_an_inode_is_refused_for_client_lookup_and_writes(
    backend, tmp_path, fake_chroma, monkeypatch
):
    palace = _fake_palace(tmp_path / "palace")
    _stat_without_inode_for(monkeypatch, palace)

    # Its identity key would be its path text, so no cached client is served for it.
    with pytest.raises(PalaceIdentityError, match="no stable file identity"):
        backend.get_collection(str(palace), "drawers")
    with pytest.raises(PalaceIdentityError, match="no stable file identity"):
        with mine_palace_lock(str(palace)):
            pytest.fail("a write lock was granted without a file identity")

    assert fake_chroma == [] and backend._clients == {}  # nothing was opened or cached


def test_a_replaced_directory_without_an_inode_is_never_served_a_cached_client(
    backend, tmp_path, fake_chroma, monkeypatch
):
    palace = _fake_palace(tmp_path / "palace")
    _stat_without_inode_for(monkeypatch, palace)
    with pytest.raises(PalaceIdentityError):
        backend.get_collection(str(palace), "drawers")
    os.rename(palace, tmp_path / "palace_replaced")  # replaced under the same path text ...
    _fake_palace(palace)
    _stat_without_inode_for(monkeypatch, palace)

    with pytest.raises(PalaceIdentityError, match="no stable file identity"):  # ... still refused
        backend.get_collection(str(palace), "drawers")
    with pytest.raises(PalaceIdentityError, match="no stable file identity"):
        backend.reopen_palace_view(str(palace))
    with pytest.raises(PalaceIdentityError, match="no stable file identity"):
        ChromaBackend.make_client(str(palace))
    assert fake_chroma == [] and backend._clients == {}


def test_a_write_refuses_when_the_inode_disappears_after_open(tmp_path, monkeypatch):
    palace = _fake_palace(tmp_path / "palace")
    collection = _fake_collection_on(palace)  # captured with a real inode
    _stat_without_inode_for(monkeypatch, palace)

    with pytest.raises(PalaceIdentityError, match="no longer the directory that was opened"):
        _drawer(collection)

    collection.upsert.assert_not_called()


def test_a_write_refuses_when_the_opened_path_stops_being_a_directory(tmp_path):
    palace = _fake_palace(tmp_path / "palace")
    collection = _fake_collection_on(palace)
    os.remove(palace / "chroma.sqlite3")
    os.rmdir(palace)
    palace.write_bytes(b"not a directory")  # a file now sits where the palace was

    with pytest.raises(PalaceIdentityError, match="no longer a directory"):
        _drawer(collection)

    collection.upsert.assert_not_called()


# --- managed write scope: a scope bound to a file identity never falls back to path text ---

from contextlib import contextmanager  # noqa: E402

from mempalace import write_receipts as _wr  # noqa: E402


@contextmanager
def _creating_lock(target):
    """A stand-in lock factory that, like mine_palace_lock, creates a missing palace."""
    path = target.path if hasattr(target, "path") else target
    os.makedirs(path, exist_ok=True)
    yield capture_palace_identity(path)


@pytest.mark.parametrize("replacement", ["deleted", "file"])
def test_a_scope_refuses_a_locked_palace_that_is_gone_or_now_a_file(tmp_path, replacement):
    palace = tmp_path / "palace"
    palace.mkdir()
    with _wr.managed_write_scope(str(palace), lock_factory=_creating_lock) as scope:
        assert scope.file_id is not None
        os.rmdir(palace)
        if replacement == "file":
            palace.write_bytes(b"not a directory")
        with pytest.raises(_wr.ReceiptRecoveryError):
            _wr._require_managed_write_scope(str(palace))
        with pytest.raises(_wr.ReceiptRecoveryError):
            with _wr.managed_write_scope(str(palace), lock_factory=_creating_lock):
                pass


def test_a_scope_whose_lock_created_the_palace_binds_its_file_identity(tmp_path):
    palace = tmp_path / "new-palace"
    with _wr.managed_write_scope(str(palace), lock_factory=_creating_lock) as scope:
        assert palace.is_dir()
        assert scope.file_id == capture_palace_identity(str(palace)).file_id
        _wr._require_managed_write_scope(str(palace))  # the same directory is accepted
        os.rmdir(palace)
        palace.mkdir()  # a new directory at the same path
        if capture_palace_identity(str(palace)).file_id == scope.file_id:
            pytest.skip("the filesystem reused the file id for the new directory")
        with pytest.raises(_wr.ReceiptRecoveryError):
            _wr._require_managed_write_scope(str(palace))
