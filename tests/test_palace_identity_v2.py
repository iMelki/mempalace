"""Palace identity, part 2: chromadb's path-bound system and the lock's yielded identity.

* chromadb 1.5.7 reuses one "system" per persist directory, found by PATH TEXT. A
  directory replaced under the same path must never inherit the old directory's system.
  These tests use the REAL chromadb client, not the fake one.
* ``mine_palace_lock`` yields the :class:`PalaceIdentity` it locked, and
  ``managed_write_scope`` binds exactly that identity. There is no path-equality fallback
  and no second stat of the path after the lock is held.
"""

import os
import threading
import time
from contextlib import contextmanager

import chromadb
import pytest
from chromadb.api.shared_system_client import SharedSystemClient

from mempalace import write_receipts as _wr
from mempalace.backends import chroma as chroma_module
from mempalace.backends.chroma import ChromaBackend
import mempalace.palace as palace_module
from mempalace.palace import exclusive_palace_writer, mine_palace_lock
from mempalace.palace_identity import PalaceIdentity, PalaceIdentityError, capture_palace_identity


@pytest.fixture
def backends():
    opened = []

    def make():
        backend = ChromaBackend()
        opened.append(backend)
        return backend

    yield make
    for backend in opened:
        backend.close()


def _live_path(palace):
    return capture_palace_identity(str(palace)).path


# ── Fix 1: the path-bound chromadb system ─────────────────────────────────────


def test_a_stale_system_for_a_replaced_directory_is_evicted_before_the_new_open(backends, tmp_path):
    palace = tmp_path / "palace"
    first = backends()
    old = first.get_collection(str(palace), "drawers", create=True)
    old.add(documents=["old directory"], ids=["old-1"])
    path = _live_path(palace)
    stale = SharedSystemClient._identifier_to_system[path]
    # The system outlived its handles (a leaked reference) and was recorded for another
    # directory, so the path now names a directory it was not opened for.
    SharedSystemClient._identifier_to_refcount.pop(path)
    chroma_module._PATH_BOUND_KEYS[path] = (("replaced", 0), stale)
    first._clients.clear()
    first._freshness.clear()
    first._key_paths.clear()
    first._handles.clear()  # the raw client is deliberately leaked; nothing closes it later

    new = backends().get_collection(str(palace), "drawers", create=True)

    assert SharedSystemClient._identifier_to_system[path] is not stale  # a fresh system
    assert new.count() == 1  # the same files, read through the new system
    new.add(documents=["new"], ids=["new-1"])
    assert new.count() == 2


def test_a_live_system_for_another_directory_refuses_while_its_handles_are_open(backends, tmp_path):
    palace = tmp_path / "palace"
    first = backends()
    old = first.get_collection(str(palace), "drawers", create=True)
    old.add(documents=["old directory"], ids=["old-1"])
    path = _live_path(palace)
    system = SharedSystemClient._identifier_to_system[path]
    # The path now names a different directory than the one the live system was opened for.
    chroma_module._PATH_BOUND_KEYS[path] = (("replaced", 0), system)

    with pytest.raises(PalaceIdentityError, match="still open"):
        backends().get_collection(str(palace), "drawers", create=True)

    assert SharedSystemClient._identifier_to_system[path] is system  # nothing was evicted
    assert old.count() == 1  # the old handle still works


def test_a_really_replaced_directory_is_refused_or_gets_a_fresh_system(backends, tmp_path):
    palace = tmp_path / "palace"
    first = backends()
    old = first.get_collection(str(palace), "drawers", create=True)
    old.add(documents=["old directory"], ids=["old-1"])
    path = _live_path(palace)
    system = SharedSystemClient._identifier_to_system[path]
    try:
        os.rename(palace, tmp_path / "palace_replaced")
    except OSError:
        pytest.skip("this platform refuses to rename a directory an open database holds")
    palace.mkdir()

    try:
        new = backends().get_collection(str(palace), "drawers", create=True)
    except PalaceIdentityError:
        return  # refused while the old handles are open
    assert SharedSystemClient._identifier_to_system[path] is not system
    assert new.count() == 0


def test_reopening_the_same_directory_still_shares_its_system(backends, tmp_path):
    palace = tmp_path / "palace"
    first = backends()
    first.get_collection(str(palace), "drawers", create=True).add(documents=["a"], ids=["a-1"])
    path = _live_path(palace)
    system = SharedSystemClient._identifier_to_system[path]

    again = backends().get_collection(str(palace), "drawers", create=True)

    assert SharedSystemClient._identifier_to_system[path] is system
    assert again.count() == 1


# ── Fix 2: the lock yields the identity it locked ─────────────────────────────


def test_mine_palace_lock_yields_the_identity_it_locked(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    with mine_palace_lock(str(palace)) as locked:
        assert isinstance(locked, PalaceIdentity)
        assert locked.key == capture_palace_identity(str(palace)).key
    fresh = tmp_path / "fresh"  # a path that does not exist yet is created, then identified
    with mine_palace_lock(str(fresh)) as locked:
        assert fresh.is_dir() and locked.key == capture_palace_identity(str(fresh)).key


def test_a_scope_refuses_a_directory_replaced_between_the_lock_and_the_scope(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()

    @contextmanager
    def lock_then_replace(target):
        with mine_palace_lock(target) as locked:
            os.rename(palace, tmp_path / "palace_replaced")
            palace.mkdir()  # another directory now has the locked directory's path
            yield locked

    with pytest.raises(PalaceIdentityError):
        with _wr.managed_write_scope(str(palace), lock_factory=lock_then_replace):
            pytest.fail("the scope must not open on a replaced directory")


def test_a_scope_over_a_new_palace_never_rebinds_to_a_replacement(tmp_path):
    palace = tmp_path / "new-palace"

    @contextmanager
    def create_lock_then_replace(target):
        with mine_palace_lock(target) as locked:  # creates the directory it locks
            os.rename(palace, tmp_path / "palace_replaced")
            palace.mkdir()
            yield locked

    with pytest.raises(PalaceIdentityError):
        with _wr.managed_write_scope(str(palace), lock_factory=create_lock_then_replace):
            pytest.fail("the scope must bind the locked directory, not whatever is there now")


@pytest.mark.parametrize("yielded", ["nothing", "path-text"])
def test_a_scope_refuses_a_lock_factory_that_yields_no_identity(tmp_path, yielded):
    palace = tmp_path / "palace"
    palace.mkdir()

    @contextmanager
    def careless_lock(target):
        yield None if yielded == "nothing" else str(palace)

    with pytest.raises(PalaceIdentityError):
        with _wr.managed_write_scope(str(palace), lock_factory=careless_lock):
            pytest.fail("an unverifiable lock must not open a write scope")


def test_a_scope_refuses_a_lock_taken_on_another_directory(tmp_path):
    palace, other = tmp_path / "palace", tmp_path / "other"
    palace.mkdir()
    other.mkdir()

    @contextmanager
    def wrong_lock(target):
        yield capture_palace_identity(str(other))

    with pytest.raises(PalaceIdentityError):
        with _wr.managed_write_scope(str(palace), lock_factory=wrong_lock):
            pytest.fail("a lock on another directory must not open a write scope")


def test_a_scope_binds_exactly_the_identity_the_lock_yielded(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    with _wr.managed_write_scope(str(palace), lock_factory=mine_palace_lock) as scope:
        assert scope.file_id == capture_palace_identity(str(palace)).file_id


# ── Round 2: unrecorded systems, concurrent opens, a verify failure after the build ───


def test_an_unrecorded_live_system_is_foreign_and_refused_while_it_has_handles(backends, tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    path = _live_path(palace)
    direct = chromadb.PersistentClient(path=path)  # opened outside the backend: no record
    system = SharedSystemClient._identifier_to_system[path]
    assert path not in chroma_module._PATH_BOUND_KEYS

    with pytest.raises(PalaceIdentityError, match="still open"):
        backends().get_collection(str(palace), "drawers", create=True)

    assert SharedSystemClient._identifier_to_system[path] is system  # nothing was evicted
    direct.close()
    assert backends().get_collection(str(palace), "drawers", create=True).count() == 0


def test_an_unrecorded_live_system_without_handles_is_evicted_and_verified_gone(backends, tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    path = _live_path(palace)
    chromadb.PersistentClient(path=path)  # raw client, never recorded; deliberately leaked
    stale = SharedSystemClient._identifier_to_system[path]
    SharedSystemClient._identifier_to_refcount.pop(path)  # no handle is counted any more

    new = backends().get_collection(str(palace), "drawers", create=True)

    assert SharedSystemClient._identifier_to_system[path] is not stale
    new.add(documents=["fresh"], ids=["fresh-1"])
    assert new.count() == 1


def test_concurrent_opens_of_one_path_never_interleave(backends, tmp_path, monkeypatch):
    palace = tmp_path / "palace"
    palace.mkdir()
    first, second = backends(), backends()
    real = chromadb.PersistentClient
    state = {"inside": 0, "most": 0}
    guard = threading.Lock()

    def slow_persistent_client(*args, **kwargs):
        with guard:
            state["inside"] += 1
            state["most"] = max(state["most"], state["inside"])
        time.sleep(0.3)
        try:
            return real(*args, **kwargs)
        finally:
            with guard:
                state["inside"] -= 1

    monkeypatch.setattr(chromadb, "PersistentClient", slow_persistent_client)
    barrier = threading.Barrier(2)
    errors = []

    def opener(backend):
        barrier.wait()
        try:
            backend.get_collection(str(palace), "drawers", create=True)
        except Exception as exc:  # collected and asserted below
            errors.append(exc)

    threads = [threading.Thread(target=opener, args=(b,)) for b in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)

    assert not errors
    assert state["most"] == 1  # the check, build, verify and record of one path never overlap


def test_a_verify_failure_after_the_client_is_built_leaves_nothing_open_or_recorded(
    backends, tmp_path, monkeypatch
):
    palace = tmp_path / "palace"
    backend = backends()
    backend.get_collection(str(palace), "drawers", create=True).add(
        documents=["old"], ids=["old-1"]
    )
    path = _live_path(palace)
    db = os.path.join(path, "chroma.sqlite3")
    stat = os.stat(db)
    os.utime(db, (stat.st_atime, stat.st_mtime + 5))  # the cached client is now superseded
    real_client, real_verify = chromadb.PersistentClient, PalaceIdentity.verify
    built = {"yes": False}

    def building(*args, **kwargs):
        client = real_client(*args, **kwargs)
        built["yes"] = True
        return client

    def failing_verify(self, **kwargs):
        if built["yes"]:
            built["yes"] = False
            raise PalaceIdentityError("palace identity refused: moved after the build")
        return real_verify(self, **kwargs)

    monkeypatch.setattr(chromadb, "PersistentClient", building)
    monkeypatch.setattr(PalaceIdentity, "verify", failing_verify)

    with pytest.raises(PalaceIdentityError, match="moved after the build"):
        backend.get_collection(str(palace), "drawers", create=True)

    assert path not in SharedSystemClient._identifier_to_system  # new and superseded both closed
    assert path not in chroma_module._PATH_BOUND_KEYS  # nothing recorded under a stale key
    assert backend._key_paths == {}


# ── Round 2: smaller findings ─────────────────────────────────────────────────


def test_require_managed_write_scope_accepts_a_palace_identity(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    identity = capture_palace_identity(str(palace))
    with pytest.raises(_wr.ReceiptRecoveryError):
        _wr._require_managed_write_scope(identity)  # no scope held: refused, not a TypeError
    with _wr.managed_write_scope(identity, lock_factory=mine_palace_lock):
        assert _wr._require_managed_write_scope(identity) is not None


def test_a_missing_palace_on_a_filesystem_without_inodes_is_refused_and_not_created(
    tmp_path, monkeypatch
):
    real_stat = os.stat
    root = str(tmp_path)

    def stat_without_inodes(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if str(path).startswith(root):
            fields = list(result)
            fields[1] = 0  # st_ino
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(os, "stat", stat_without_inodes)
    palace = tmp_path / "new-palace"

    with pytest.raises(PalaceIdentityError, match="st_ino is 0"):
        with mine_palace_lock(str(palace)):
            pytest.fail("a writer must not be admitted without a file identity")

    assert not palace.exists()


def test_a_client_from_make_client_is_recorded_and_shared_by_the_backend(backends, tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    client = ChromaBackend.make_client(str(palace))
    try:
        path = _live_path(palace)
        system = SharedSystemClient._identifier_to_system[path]
        assert chroma_module._PATH_BOUND_KEYS[path][1] is system
        shared = backends().get_collection(str(palace), "drawers", create=True)  # not refused
        assert SharedSystemClient._identifier_to_system[path] is system
        assert shared.count() == 0
    finally:
        client.close()


# ── Round 3: offline writers open the identity they locked ────────────────────


def test_an_offline_writer_receives_the_identity_it_locked(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    with exclusive_palace_writer(str(palace), operation="test") as locked:
        assert isinstance(locked, PalaceIdentity)
        assert locked.key == capture_palace_identity(str(palace)).key
        with exclusive_palace_writer(str(palace), operation="nested") as again:
            assert again.key == locked.key  # a nested use reuses the held scope's identity


def test_a_directory_replaced_between_the_writer_lock_and_the_open_is_refused(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    with exclusive_palace_writer(str(palace), operation="test") as locked:
        os.rename(palace, tmp_path / "palace_replaced")
        palace.mkdir()  # another directory now has the locked directory's path
        with pytest.raises(PalaceIdentityError, match="no longer the directory"):
            ChromaBackend().get_collection(locked, "drawers", create=True)
    assert not (palace / "chroma.sqlite3").exists()  # nothing was opened or repaired there


def _swapping_writer(palace, tmp_path, monkeypatch):
    """Make exclusive_palace_writer replace the palace directory right after the lock."""
    real = palace_module.exclusive_palace_writer

    @contextmanager
    def swapping(path, *, operation):
        with real(path, operation=operation) as locked:
            os.rename(palace, tmp_path / "palace_replaced")
            palace.mkdir()
            (palace / "chroma.sqlite3").write_bytes(b"db")  # looks like a palace
            yield locked

    monkeypatch.setattr(palace_module, "exclusive_palace_writer", swapping)


def test_compress_refuses_a_directory_replaced_after_the_lock(tmp_path, monkeypatch):
    import argparse

    from mempalace.cli import cmd_compress

    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").write_bytes(b"db")
    _swapping_writer(palace, tmp_path, monkeypatch)
    args = argparse.Namespace(palace=str(palace), wing=None, dry_run=True, config=None)

    with pytest.raises(PalaceIdentityError, match="no longer the directory"):
        cmd_compress(args)


def test_repair_refuses_a_directory_replaced_after_the_lock(tmp_path, monkeypatch):
    import argparse

    from mempalace.cli import cmd_repair

    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").write_bytes(b"db")
    _swapping_writer(palace, tmp_path, monkeypatch)
    args = argparse.Namespace(palace=str(palace), yes=True)

    with pytest.raises(PalaceIdentityError, match="no longer the directory"):
        cmd_repair(args)


# ── Round 3b: teardown, same-backend serialization, re-verify before the pre-open pass ──


@pytest.fixture(autouse=True)
def _no_poisoned_paths():
    yield
    chroma_module._POISONED_PATHS.clear()


def test_a_failed_teardown_keeps_the_entries_and_refuses_now_and_later(
    backends, tmp_path, monkeypatch
):
    palace = tmp_path / "palace"
    palace.mkdir()
    path = _live_path(palace)
    chromadb.PersistentClient(path=path)  # raw client, never recorded; deliberately leaked
    stale = SharedSystemClient._identifier_to_system[path]
    SharedSystemClient._identifier_to_refcount.pop(path)

    def failing_stop():
        raise RuntimeError("teardown failed")

    monkeypatch.setattr(stale, "stop", failing_stop)
    built = []
    real = chromadb.PersistentClient
    monkeypatch.setattr(chromadb, "PersistentClient", lambda **kw: built.append(kw) or real(**kw))

    for _attempt in range(2):  # the refusal is sticky: a later attempt is refused too
        with pytest.raises(PalaceIdentityError, match="could not be stopped|stays refused"):
            backends().get_collection(str(palace), "drawers", create=True)

    assert SharedSystemClient._identifier_to_system[path] is stale  # entries kept
    assert built == []  # nothing was constructed beside the old system


def test_two_callers_of_one_backend_build_once_and_share_the_client(
    backends, tmp_path, monkeypatch
):
    palace = tmp_path / "palace"
    palace.mkdir()
    backend = backends()
    real = chromadb.PersistentClient
    built = []

    def slow_persistent_client(*args, **kwargs):
        built.append(1)
        time.sleep(0.3)
        return real(*args, **kwargs)

    monkeypatch.setattr(chromadb, "PersistentClient", slow_persistent_client)
    barrier = threading.Barrier(2)
    clients, errors = [], []

    def opener():
        barrier.wait()
        try:
            clients.append(backend._client(str(palace)))
        except Exception as exc:  # collected and asserted below
            errors.append(exc)

    threads = [threading.Thread(target=opener) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)

    assert not errors
    assert len(built) == 1  # the second caller reused the first's client
    assert clients[0] is clients[1]


def test_an_error_before_construction_releases_the_superseded_client(
    backends, tmp_path, monkeypatch
):
    palace = tmp_path / "palace"
    backend = backends()
    backend.get_collection(str(palace), "drawers", create=True).add(
        documents=["old"], ids=["old-1"]
    )
    path = _live_path(palace)
    db = os.path.join(path, "chroma.sqlite3")
    stat = os.stat(db)
    os.utime(db, (stat.st_atime, stat.st_mtime + 5))  # the cached client is now superseded

    def failing_prepare(_path):
        raise RuntimeError("pre-open pass failed")

    monkeypatch.setattr(ChromaBackend, "_prepare_palace_for_open", staticmethod(failing_prepare))

    with pytest.raises(RuntimeError, match="pre-open pass failed"):
        backend.get_collection(str(palace), "drawers", create=True)

    assert path not in SharedSystemClient._identifier_to_system  # the superseded one was closed
    assert backend._clients == {} and backend._key_paths == {}


def test_the_identity_is_verified_inside_the_mutex_before_the_pre_open_pass(
    backends, tmp_path, monkeypatch
):
    palace = tmp_path / "palace"
    palace.mkdir()
    identity = capture_palace_identity(str(palace))
    real_lock = chroma_module._path_bound_lock
    prepared = []

    class ReplacingLock:
        """Replaces the directory while the caller waits for the mutex."""

        def __init__(self, path):
            self.inner = real_lock(path)

        def __enter__(self):
            self.inner.acquire()
            os.rename(palace, tmp_path / "palace_replaced")
            palace.mkdir()
            return self

        def __exit__(self, *exc):
            self.inner.release()

    monkeypatch.setattr(chroma_module, "_path_bound_lock", ReplacingLock)
    monkeypatch.setattr(
        ChromaBackend, "_prepare_palace_for_open", staticmethod(lambda p: prepared.append(p))
    )

    with pytest.raises(PalaceIdentityError, match="no longer the directory"):
        backends()._client(identity)

    assert prepared == []  # the pre-open pass never touched the replacement directory


def test_the_mutation_boundary_reverifies_a_passed_identity_against_the_directory(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    identity = capture_palace_identity(str(palace))
    with _wr.managed_write_scope(identity, lock_factory=mine_palace_lock):
        assert _wr._require_managed_write_scope(identity) is not None
        os.rename(palace, tmp_path / "palace_replaced")
        palace.mkdir()  # same path text, another directory
        with pytest.raises(PalaceIdentityError, match="no longer the directory"):
            _wr._require_managed_write_scope(identity)


# ── Round 4: make_client shares the verified step; no directory on an inode-less volume ──


def test_make_client_verifies_the_identity_inside_the_mutex_before_the_pre_open_pass(
    tmp_path, monkeypatch
):
    palace = tmp_path / "palace"
    palace.mkdir()
    real_lock = chroma_module._path_bound_lock
    prepared = []

    class ReplacingLock:
        """Replaces the directory while the caller waits for the mutex."""

        def __init__(self, path):
            self.inner = real_lock(path)

        def __enter__(self):
            self.inner.acquire()
            os.rename(palace, tmp_path / "palace_replaced")
            palace.mkdir()
            return self

        def __exit__(self, *exc):
            self.inner.release()

    monkeypatch.setattr(chroma_module, "_path_bound_lock", ReplacingLock)
    monkeypatch.setattr(
        ChromaBackend, "_prepare_palace_for_open", staticmethod(lambda p: prepared.append(p))
    )

    with pytest.raises(PalaceIdentityError, match="no longer the directory"):
        ChromaBackend.make_client(str(palace))

    assert prepared == []  # the pre-open pass never touched the replacement directory


@pytest.mark.parametrize("opener", ["client", "make_client", "get_collection"])
def test_a_missing_palace_on_an_inode_less_volume_is_refused_before_it_is_created(
    backends, tmp_path, monkeypatch, opener
):
    real_stat = os.stat
    root = str(tmp_path)

    def stat_without_inodes(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if str(path).startswith(root):
            fields = list(result)
            fields[1] = 0  # st_ino
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(os, "stat", stat_without_inodes)
    palace = tmp_path / "new-palace"
    backend = backends()
    calls = {
        "client": lambda: backend._client(str(palace)),
        "make_client": lambda: ChromaBackend.make_client(str(palace)),
        "get_collection": lambda: backend.get_collection(str(palace), "drawers", create=True),
    }

    with pytest.raises(PalaceIdentityError, match="st_ino is 0"):
        calls[opener]()

    assert not palace.exists()  # nothing was created on a volume that cannot identify it


# ── Round 5: compress writes its closets through the locked identity too ──────────


def test_compress_refuses_to_write_closets_when_the_directory_is_replaced_after_the_read(
    tmp_path, monkeypatch
):
    import argparse

    from chromadb.errors import NotFoundError

    from mempalace.cli import cmd_compress

    palace = tmp_path / "palace"
    palace.mkdir()
    created, upserted = [], []

    class ClosetsCollection:
        def upsert(self, **kwargs):
            upserted.append(kwargs)

    class DrawersCollection:
        def get(self, **_kwargs):
            # The only read: once its rows are in hand, the directory is replaced, before the
            # closets are written.
            rows = {
                "documents": ["Some long drawer text to compress for the closets."],
                "metadatas": [{"wing": "w", "room": "r", "source_file": "a.txt"}],
                "ids": ["d1"],
            }
            os.rename(palace, tmp_path / "palace_replaced")
            palace.mkdir()
            return rows

    drawers = DrawersCollection()

    class FakeClient:
        def get_collection(self, name, **_kwargs):
            if name == "mempalace_drawers":
                return drawers
            raise NotFoundError(name)

        def create_collection(self, name, **_kwargs):
            created.append(name)
            return ClosetsCollection()

        def close(self):
            pass

    monkeypatch.setattr(chromadb, "PersistentClient", lambda **_kw: FakeClient())
    monkeypatch.setattr(ChromaBackend, "_prepare_palace_for_open", staticmethod(lambda _p: None))
    monkeypatch.setattr(ChromaBackend, "_resolve_embedding_function", staticmethod(lambda: None))
    monkeypatch.setattr(chroma_module, "_pin_hnsw_threads", lambda _collection: None)
    args = argparse.Namespace(palace=str(palace), wing=None, dry_run=False, config=None)

    with pytest.raises(PalaceIdentityError, match="no longer the directory"):
        cmd_compress(args)

    assert created == [] and upserted == []  # nothing was written into the other palace


def test_a_failed_last_close_poisons_the_path_although_the_registry_is_empty(
    backends, tmp_path, monkeypatch
):
    # ChromaDB removes the registry entry before stop() on the last close. A stop() that
    # fails there must not leave the path looking free for the next open.
    palace = tmp_path / "palace"
    backend = backends()
    backend.get_collection(str(palace), "drawers", create=True)
    path = _live_path(palace)
    system = SharedSystemClient._identifier_to_system[path]
    real_stop = system.stop

    def failing_stop():
        raise RuntimeError("teardown failed")

    monkeypatch.setattr(system, "stop", failing_stop)
    try:
        with pytest.raises(RuntimeError, match="teardown failed"):
            backend.close_palace(str(palace))
        assert path not in SharedSystemClient._identifier_to_system  # registry looks free
        assert chroma_module._POISONED_PATHS[path] == "RuntimeError"
        built = []
        real = chromadb.PersistentClient
        monkeypatch.setattr(
            chromadb, "PersistentClient", lambda **kw: built.append(kw) or real(**kw)
        )
        with pytest.raises(PalaceIdentityError, match="stays refused"):
            backends().get_collection(str(palace), "drawers", create=True)
        assert built == []
    finally:
        real_stop()


def test_a_successful_last_close_forgets_the_path_record(backends, tmp_path):
    palace = tmp_path / "palace"
    backend = backends()
    backend.get_collection(str(palace), "drawers", create=True)
    path = _live_path(palace)
    assert path in chroma_module._PATH_BOUND_KEYS

    backend.close_palace(str(palace))

    assert path not in SharedSystemClient._identifier_to_system
    assert path not in chroma_module._PATH_BOUND_KEYS  # no stopped system kept alive
    assert path not in chroma_module._POISONED_PATHS


def test_closing_one_of_two_sharing_clients_keeps_the_path_record(backends, tmp_path):
    palace = tmp_path / "palace"
    first, second = backends(), backends()
    first.get_collection(str(palace), "drawers", create=True)
    second.get_collection(str(palace), "drawers", create=True)
    path = _live_path(palace)

    first.close_palace(str(palace))

    assert path in SharedSystemClient._identifier_to_system
    assert chroma_module._PATH_BOUND_KEYS[path][1] is SharedSystemClient._identifier_to_system[path]


def test_create_refuses_an_inode_zero_directory_before_changing_its_mode(
    backends, tmp_path, monkeypatch
):
    palace = tmp_path / "palace"
    palace.mkdir()
    palace.chmod(0o755)
    real = os.stat(palace)
    no_inode = os.stat_result((real.st_mode, 0, *tuple(real)[2:10]))
    monkeypatch.setattr(
        chroma_module,
        "_capture_for_open",
        lambda _path: PalaceIdentity(path=str(palace), stat_result=no_inode),
    )
    chmods = []
    real_chmod = os.chmod
    monkeypatch.setattr(
        chroma_module.os, "chmod", lambda p, m, *a, **k: chmods.append(p) or real_chmod(p, m)
    )

    with pytest.raises(PalaceIdentityError, match="no stable file identity"):
        backends().get_collection(str(palace), "drawers", create=True)

    assert chmods == []
    if os.name != "nt":
        assert palace.stat().st_mode & 0o777 == 0o755


def test_a_close_holds_the_path_lock_until_its_record_cleanup_is_done(
    backends, tmp_path, monkeypatch
):
    # Another open of the same path must not record a fresh system between the final close
    # and the cleanup of the dead record, or the cleanup could drop that fresh record.
    import mempalace.native_lifecycle as lifecycle

    palace = tmp_path / "palace"
    backend = backends()
    backend.get_collection(str(palace), "drawers", create=True)
    path = _live_path(palace)
    real_close = lifecycle.close_chroma_client
    seen = []

    def close_then_probe(client, **kwargs):
        result = real_close(client, **kwargs)
        lock = chroma_module._path_bound_lock(path)
        probe = threading.Thread(target=lambda: seen.append(lock.acquire(blocking=False)))
        probe.start()
        probe.join()
        return result

    monkeypatch.setattr(lifecycle, "close_chroma_client", close_then_probe)
    backend.close_palace(str(palace))

    assert seen == [False]  # another thread could not take the path between the two steps
    assert path not in chroma_module._PATH_BOUND_KEYS
