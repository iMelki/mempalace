"""Palace identity, part 2: chromadb's path-bound system and the lock's yielded identity.

* chromadb 1.5.7 reuses one "system" per persist directory, found by PATH TEXT. A
  directory replaced under the same path must never inherit the old directory's system.
  These tests use the REAL chromadb client, not the fake one.
* ``mine_palace_lock`` yields the :class:`PalaceIdentity` it locked, and
  ``managed_write_scope`` binds exactly that identity. There is no path-equality fallback
  and no second stat of the path after the lock is held.
"""

import gc
import os
from contextlib import contextmanager

import pytest
from chromadb.api.shared_system_client import SharedSystemClient

from mempalace import write_receipts as _wr
from mempalace.backends import chroma as chroma_module
from mempalace.backends.chroma import ChromaBackend
from mempalace.palace import mine_palace_lock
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
    first.close()
    del old
    gc.collect()
    assert path not in SharedSystemClient._identifier_to_system  # chromadb released it
    # Windows refuses to rename a directory an open database holds: closed above first.
    os.rename(palace, tmp_path / "palace_replaced")  # the old directory goes away ...
    # A system that outlived its handles (a leaked reference): still reachable by path.
    SharedSystemClient._identifier_to_system[path] = stale

    second = backends()
    new = second.get_collection(str(palace), "drawers", create=True)  # ... another takes its path

    assert SharedSystemClient._identifier_to_system[path] is not stale  # a fresh system
    assert new.count() == 0  # the new directory's own (empty) database, not the old one's
    new.add(documents=["new directory"], ids=["new-1"])
    assert new.count() == 1


def test_a_live_system_for_another_directory_refuses_while_its_handles_are_open(backends, tmp_path):
    palace = tmp_path / "palace"
    first = backends()
    old = first.get_collection(str(palace), "drawers", create=True)
    old.add(documents=["old directory"], ids=["old-1"])
    path = _live_path(palace)
    system = SharedSystemClient._identifier_to_system[path]
    # The path now names a different directory than the one the live system was opened for.
    chroma_module._PATH_BOUND_KEYS[path] = ("replaced", 0)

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
