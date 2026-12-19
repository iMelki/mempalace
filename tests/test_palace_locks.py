"""Tests for mine_palace_lock — the per-palace non-blocking mine guard.

Covers the fix for the runaway mine fan-out described alongside issues
#974 and #965: if N copies of `mempalace mine` are spawned concurrently
against the same palace, they must collapse to a single runner rather
than queue as waiters that will drive parallel HNSW inserts. Mines
against *different* palaces must still be free to run in parallel.
"""

from __future__ import annotations

import hashlib
import multiprocessing
import os
import sys
import threading
import time

import pytest

import mempalace.palace as palace_mod
from mempalace.palace import (
    MineAlreadyRunning,
    _write_lock_holder,
    mine_global_lock,
    mine_lock,
    mine_palace_lock,
    reap_stale_mine_locks,
)
from mempalace.palace_identity import capture_palace_identity, lock_digest


def _get_mp_context():
    """Always use ``spawn`` — ``fork`` deadlocks under modern Python.

    The parent (pytest + chromadb + onnxruntime) is multi-threaded by the time
    these tests run. ``fork`` snapshots that state into the child without the
    threads that hold the locks, which Python 3.13 explicitly warns about and
    which deadlocks the CI runners. macOS additionally forbids
    fork-without-exec via CoreFoundation. ``spawn`` re-imports the package in
    the child (slower, but safe) and inherits ``os.environ`` — including the
    monkeypatched ``HOME`` — which is all these lock-file tests need.
    """
    return multiprocessing.get_context("spawn")


def _isolate_home(monkeypatch, tmp_path):
    """Point ``~`` at ``tmp_path`` on both POSIX (HOME) and Windows (USERPROFILE)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# On Windows a child process is started with "spawn": a brand new interpreter
# that has to re-import mempalace, and therefore chromadb, before it can take
# the lock. On an idle machine that takes a couple of seconds. Inside a loaded
# full-suite run it can take considerably longer, and the previous five-second
# allowance was measured expiring there while passing every time this test was
# run on its own — the classic "only fails in the full suite" flake, with no
# shared state involved. These budgets cover interpreter startup, which is
# setup and not the behaviour under test, so they are deliberately generous.
# A real failure still reports quickly because the waits end the moment the
# child process dies.
_CHILD_STARTUP_BUDGET_SECONDS = 60.0
# How long the child keeps holding the lock while waiting to be released.
# Must comfortably outlast the parent's own work, or the child would let go
# early and the parent's "second acquire is rejected" assertion would fail for
# a reason that has nothing to do with locking.
_CHILD_HOLD_BUDGET_SECONDS = 120.0
_HOLD_TIMED_OUT_EXIT_CODE = 3


def _hold_lock(palace_path: str, ready_flag: str, release_flag: str) -> None:
    """Acquire mine_palace_lock, signal readiness, wait for the release flag.

    Runs in a child process so the locking is genuinely cross-process. The
    result is reported through the process exit code, because a value returned
    from a multiprocessing target is discarded — a plain ``return 1`` here
    would still leave ``exitcode`` at 0 and the parent's check would pass no
    matter what happened.

    Exit codes: 0 acquired and released on request, 1 rejected because another
    holder had the palace, 3 gave up waiting to be released.
    """
    try:
        with mine_palace_lock(palace_path):
            # Tell the parent we hold the lock
            open(ready_flag, "w").close()
            # Wait until the parent tells us to release
            deadline = time.monotonic() + _CHILD_HOLD_BUDGET_SECONDS
            while time.monotonic() < deadline:
                if os.path.exists(release_flag):
                    sys.exit(0)
                time.sleep(0.01)
            sys.exit(_HOLD_TIMED_OUT_EXIT_CODE)
    except MineAlreadyRunning:
        sys.exit(1)


def _wait_for_child_flag(flag_path: str, process, *, description: str) -> None:
    """Wait for a child process to create ``flag_path``.

    Ends immediately if the child dies first, so a genuine failure surfaces the
    child's exit code straight away instead of consuming the whole budget.
    """
    deadline = time.monotonic() + _CHILD_STARTUP_BUDGET_SECONDS
    while True:
        if os.path.exists(flag_path):
            return
        if not process.is_alive():
            # The child may have written the flag and exited between the two
            # checks above, so look once more before calling it a failure.
            if os.path.exists(flag_path):
                return
            raise AssertionError(
                f"{description}: the child process exited with code "
                f"{process.exitcode} without signalling readiness"
            )
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"{description}: the child process did not signal readiness "
                f"within {_CHILD_STARTUP_BUDGET_SECONDS:.0f}s"
            )
        time.sleep(0.01)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_mine_palace_lock_reentrant_across_threads_same_process(tmp_path):
    """Process-wide re-entrancy: a second acquisition from a *different thread*
    of the same process passes through instead of self-conflicting.

    Regression for the MCP HTTP transport (ThreadingHTTPServer): the writer
    lease is acquired on one thread (mcp_server._acquire_mcp_writer_lock) but
    write requests are dispatched on other worker threads. With the old
    thread-local re-entrancy those handlers re-acquired the process-held flock
    and raised MineAlreadyRunning ("palace ... is held by PID <self>").
    Re-entrancy is now process-wide, so same-process cross-thread acquisition is
    a pass-through.
    """
    palace = str(tmp_path / "palace")
    os.makedirs(palace, exist_ok=True)

    outer = mine_palace_lock(palace)
    outer.__enter__()  # main thread holds the lease, like the MCP writer-lease
    try:
        result: dict = {}

        def worker():
            try:
                with mine_palace_lock(palace):
                    result["acquired"] = True
            except MineAlreadyRunning as exc:  # pragma: no cover - failure path
                result["error"] = str(exc)

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=5)

        assert not t.is_alive(), "worker thread hung acquiring the palace lock"
        assert result.get("acquired") is True, (
            f"cross-thread same-process acquisition should pass through, got: {result}"
        )
    finally:
        outer.__exit__(None, None, None)


def test_single_acquire_succeeds(tmp_path, monkeypatch):
    _isolate_home(monkeypatch, tmp_path)
    with mine_palace_lock(str(tmp_path / "palace")):
        pass  # should not raise


def test_lock_reusable_after_release(tmp_path, monkeypatch):
    _isolate_home(monkeypatch, tmp_path)
    palace = str(tmp_path / "palace")
    with mine_palace_lock(palace):
        pass
    # Re-acquire must succeed now that the previous holder released.
    with mine_palace_lock(palace):
        pass


def test_lock_path_sentinels_persist_after_release(tmp_path, monkeypatch):
    """Never unlink the palace write lock path while a contender could hold it.

    The per-source ``mine_lock`` file is removed after release by
    ``_cleanup_mine_lock_file``, which only unlinks after re-acquiring the
    current inode and makes a waiter on a stale inode retry on the current
    path (see ``tests/test_mine_lock_lifecycle.py``). The palace-level lock
    is never unlinked: its sentinel keeps the same file identity across
    releases.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    source_key = "source-to-serialize"
    with mine_lock(source_key):
        pass
    with mine_lock(source_key):
        pass

    palace = str(tmp_path / "palace")
    with mine_palace_lock(palace):
        pass
    palace_lock = (
        tmp_path
        / ".mempalace"
        / "locks"
        / ("mine_palace_" + lock_digest(capture_palace_identity(palace).key) + ".lock")
    )
    assert palace_lock.is_file()
    palace_identity = (palace_lock.stat().st_dev, palace_lock.stat().st_ino)
    with mine_palace_lock(palace):
        pass
    assert (palace_lock.stat().st_dev, palace_lock.stat().st_ino) == palace_identity


def test_slow_mine_lock_warning_uses_a_pseudonymous_key(tmp_path, monkeypatch, caplog):
    """Slow-lock diagnostics must not retain the caller's source path."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr("mempalace.palace._MINE_LOCK_WARN_THRESHOLD_SECONDS", 0.0)
    source_key = "C:/private/source/with-sensitive-name.md"
    expected_key = hashlib.sha256(source_key.encode()).hexdigest()[:16]

    with caplog.at_level("WARNING", logger="mempalace.palace"):
        with mine_lock(source_key):
            pass

    assert source_key not in caplog.text
    assert expected_key in caplog.text


def test_failed_mine_lock_attempt_is_recorded_and_warned(tmp_path, monkeypatch, caplog):
    """The Windows retry-cliff error must remain visible to #41 diagnostics."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr("mempalace.palace._MINE_LOCK_WARN_THRESHOLD_SECONDS", 0.0)

    import mempalace.palace as palace_module

    def _raise_oserror(*_args):
        raise OSError("test")

    if os.name == "nt":
        import msvcrt

        monkeypatch.setattr(msvcrt, "locking", _raise_oserror)
    else:
        import fcntl

        monkeypatch.setattr(fcntl, "flock", _raise_oserror)

    palace_module.reset_mine_lock_stats()
    with caplog.at_level("WARNING", logger="mempalace.palace"):
        with pytest.raises(OSError, match="test"):
            with mine_lock("logical://synthetic/failed-lock"):
                pass

    stats = palace_module.get_mine_lock_stats()
    assert stats["attempts"] == 1
    assert stats["successful_acquisitions"] == 0
    assert stats["failed_acquisitions"] == 1
    assert stats["max_attempt_seconds"] >= 0.0
    assert stats["max_successful_acquire_seconds"] == 0.0
    assert "failed" in caplog.text


@pytest.mark.parametrize("raw", ["0", "-1", "nan", "inf", "1e300", "9.01", "not-a-number"])
def test_mine_lock_warn_threshold_rejects_invalid_environment_values(monkeypatch, raw):
    monkeypatch.setenv("MEMPALACE_MINE_LOCK_WARN_THRESHOLD_SECONDS", raw)

    import mempalace.palace as palace_module

    assert (
        palace_module._read_positive_finite_float_from_env(
            "MEMPALACE_MINE_LOCK_WARN_THRESHOLD_SECONDS", 2.0
        )
        == 2.0
    )


def test_mine_lock_warn_threshold_accepts_a_positive_finite_environment_value(monkeypatch):
    monkeypatch.setenv("MEMPALACE_MINE_LOCK_WARN_THRESHOLD_SECONDS", "3.5")

    import mempalace.palace as palace_module

    assert (
        palace_module._read_positive_finite_float_from_env(
            "MEMPALACE_MINE_LOCK_WARN_THRESHOLD_SECONDS", 2.0
        )
        == 3.5
    )


def test_mine_lock_warn_threshold_accepts_its_reviewed_upper_bound(monkeypatch):
    monkeypatch.setenv("MEMPALACE_MINE_LOCK_WARN_THRESHOLD_SECONDS", "9")

    import mempalace.palace as palace_module

    assert (
        palace_module._read_positive_finite_float_from_env(
            "MEMPALACE_MINE_LOCK_WARN_THRESHOLD_SECONDS", 2.0
        )
        == 9.0
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 2.0),
        ("3.5", 3.5),
        ("0", 2.0),
        ("nan", 2.0),
        ("inf", 2.0),
        ("1e300", 2.0),
        ("not-a-number", 2.0),
    ],
)
def test_mine_lock_threshold_env_is_applied_during_a_fresh_module_import(
    monkeypatch, raw, expected
):
    """The import-time warning threshold must never make startup fragile.

    ``mempalace.palace`` is a package of exec'd fragments that refuse to load
    under any other module name, so the fresh import runs in a child
    interpreter with the variable set (or unset) in its environment.
    """
    import subprocess

    env = dict(os.environ)
    env.pop("MEMPALACE_MINE_LOCK_WARN_THRESHOLD_SECONDS", None)
    if raw is not None:
        env["MEMPALACE_MINE_LOCK_WARN_THRESHOLD_SECONDS"] = raw
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "import mempalace.palace as p; print(repr(p._MINE_LOCK_WARN_THRESHOLD_SECONDS))",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    assert float(out.stdout.strip().splitlines()[-1]) == expected


def test_same_palace_serializes_across_processes(tmp_path, monkeypatch):
    """Two processes contending for the same palace: second must be rejected."""
    _isolate_home(monkeypatch, tmp_path)
    palace = str(tmp_path / "palace")
    ready = str(tmp_path / "ready")
    release = str(tmp_path / "release")

    ctx = _get_mp_context()
    holder = ctx.Process(target=_hold_lock, args=(palace, ready, release))
    holder.start()
    try:
        _wait_for_child_flag(ready, holder, description="holder failed to acquire the lock")

        # From the parent, we must not be able to acquire the same palace lock
        with pytest.raises(MineAlreadyRunning):
            with mine_palace_lock(palace):
                pytest.fail("second acquire of same palace should have raised")
    finally:
        open(release, "w").close()
        holder.join(timeout=_CHILD_STARTUP_BUDGET_SECONDS)
        assert holder.exitcode == 0


def test_a_rejected_child_reports_a_nonzero_exit_code(tmp_path, monkeypatch):
    """The child's outcome has to actually reach the parent.

    A value returned from a multiprocessing target is thrown away, so the
    previous helper's ``return 1`` left ``exitcode`` at 0 and the parent's
    ``assert holder.exitcode == 0`` passed even when the child had been
    rejected outright. This proves the exit code now carries the result.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    palace = str(tmp_path / "palace")
    ready = str(tmp_path / "ready")
    release = str(tmp_path / "release")

    ctx = _get_mp_context()
    with mine_palace_lock(palace):
        loser = ctx.Process(target=_hold_lock, args=(palace, ready, release))
        loser.start()
        loser.join(timeout=_CHILD_STARTUP_BUDGET_SECONDS)

    assert loser.exitcode == 1
    assert not os.path.exists(ready)


def test_different_palaces_dont_conflict(tmp_path, monkeypatch):
    """Mines against different palaces must NOT block each other."""
    _isolate_home(monkeypatch, tmp_path)
    palace_a = str(tmp_path / "palace_a")
    palace_b = str(tmp_path / "palace_b")
    ready = str(tmp_path / "ready_a")
    release = str(tmp_path / "release_a")

    ctx = _get_mp_context()
    holder = ctx.Process(target=_hold_lock, args=(palace_a, ready, release))
    holder.start()
    try:
        _wait_for_child_flag(ready, holder, description="holder failed to acquire the lock")

        # Different palace — must succeed even while palace_a is held
        with mine_palace_lock(palace_b):
            pass  # no exception expected
    finally:
        open(release, "w").close()
        holder.join(timeout=_CHILD_STARTUP_BUDGET_SECONDS)
        assert holder.exitcode == 0


def test_palace_path_is_normalized(tmp_path, monkeypatch):
    """Relative and absolute forms of the same path must use the same lock.

    Cross-process variant: a child holds the absolute form, a relative form
    in the parent must hash to the same lock key and raise
    ``MineAlreadyRunning``. (The same-thread case is now a re-entrant
    pass-through by design — see ``test_reentrant_same_thread_passes_through``
    — so we exercise the normalization invariant across a process boundary
    where re-entrance does not apply.)
    """
    _isolate_home(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    os.makedirs(tmp_path / "palace", exist_ok=True)
    absolute = str(tmp_path / "palace")
    ready = str(tmp_path / "ready")
    release = str(tmp_path / "release")

    ctx = _get_mp_context()
    holder = ctx.Process(target=_hold_lock, args=(absolute, ready, release))
    holder.start()
    try:
        for _ in range(500):
            if os.path.exists(ready):
                break
            time.sleep(0.01)
        assert os.path.exists(ready), "holder failed to acquire lock in time"

        # Parent holds CWD = tmp_path so "palace" is the same on-disk dir as
        # the absolute form. The lock key is sha256(realpath+normcase) so the
        # two forms must collide.
        with pytest.raises(MineAlreadyRunning):
            with mine_palace_lock("palace"):
                pytest.fail("normalized path collision should have raised")
    finally:
        open(release, "w").close()
        holder.join(timeout=5)


def test_reentrant_same_thread_passes_through(tmp_path, monkeypatch):
    """Same thread re-acquiring the same palace lock must not deadlock or raise.

    This is the invariant that makes ``ChromaCollection`` write methods
    (which take ``mine_palace_lock`` for MCP/direct-writer protection)
    compose with ``miner.mine()`` (which already holds the lock for the
    entire mine pipeline). Without the per-thread re-entrant guard the inner
    acquire would self-deadlock on the outer flock.
    """
    _isolate_home(monkeypatch, tmp_path)
    palace = str(tmp_path / "palace")
    with mine_palace_lock(palace):
        # Re-enter from the same thread — must yield without raising or hanging.
        with mine_palace_lock(palace):
            pass
        # After the inner exits, the outer is still held. Use spawn so the
        # child does not inherit the parent's open lock fd or SQLite/Chroma
        # process state from the full test suite.
        ctx = _get_mp_context()
        result_q = ctx.Queue()
        child = ctx.Process(target=_try_acquire_expect_busy, args=(palace, result_q))
        try:
            child.start()
            assert result_q.get(timeout=10) == "busy", (
                "outer lock should still be held by parent after inner re-entrant exit"
            )
            child.join(timeout=5)
            assert child.exitcode == 0
        finally:
            if child.is_alive():
                child.terminate()
                child.join(timeout=5)


def _try_acquire_expect_busy(palace_path, result_q):
    """Helper: try to acquire, push 'busy' (raised) or 'free' (acquired) into queue."""
    try:
        with mine_palace_lock(palace_path):
            result_q.put("free")
    except MineAlreadyRunning:
        result_q.put("busy")


def _hold_lock_send_pid(palace_path: str, ready_flag: str, release_flag: str, pid_q) -> None:
    """Acquire the lock, push our PID + cmdline through the queue, then wait."""
    import sys as _sys

    try:
        with mine_palace_lock(palace_path):
            pid_q.put((os.getpid(), list(_sys.argv[:3])))
            open(ready_flag, "w").close()
            for _ in range(500):
                if os.path.exists(release_flag):
                    return
                time.sleep(0.01)
    except MineAlreadyRunning:
        pid_q.put(("error", "raised"))


def test_lock_failure_message_names_holder(tmp_path, monkeypatch):
    """Regression #1264: failed acquire must identify the holder by PID.

    Before this fix, a `mempalace mine` colliding with another writer
    (mine, MCP server, anything taking mine_palace_lock) saw a generic
    "another `mempalace mine` is already running" message and exited
    silently. The operator had no signal of which process to wait for
    or stop. The new message includes ``PID N`` so the holder can be
    identified directly.
    """
    _isolate_home(monkeypatch, tmp_path)
    palace = str(tmp_path / "palace")
    ready = str(tmp_path / "ready")
    release = str(tmp_path / "release")

    ctx = _get_mp_context()
    pid_q = ctx.Queue()
    holder = ctx.Process(target=_hold_lock_send_pid, args=(palace, ready, release, pid_q))
    holder.start()
    try:
        for _ in range(500):
            if os.path.exists(ready):
                break
            time.sleep(0.01)
        assert os.path.exists(ready), "holder failed to acquire lock in time"
        holder_pid, _holder_argv = pid_q.get(timeout=2)

        with pytest.raises(MineAlreadyRunning) as excinfo:
            with mine_palace_lock(palace):
                pytest.fail("second acquire of same palace should have raised")

        msg = str(excinfo.value)
        assert f"PID {holder_pid}" in msg, (
            f"lock-failure message must name the holder PID; got: {msg!r}"
        )
    finally:
        open(release, "w").close()
        holder.join(timeout=5)


def test_write_lock_holder_writes_utf8_bytes_for_non_ascii_argv(tmp_path, monkeypatch):
    """Regression #1435: lock-holder identity must be written as UTF-8 bytes.

    The holder byte count and the on-disk bytes must agree even when argv
    contains characters that are not representable in a Windows ANSI codepage.
    """
    monkeypatch.setattr(
        sys,
        "argv",
        ["mempalace", "mine", "café/北"],
    )

    lock_path = tmp_path / "holder.lock"
    lock_path.write_bytes(b"\0stale-holder-identity-that-must-be-truncated")

    with lock_path.open("r+b") as lock_file:
        _write_lock_holder(lock_file)

    ident = f"{os.getpid()} {' '.join(sys.argv[:3])}".strip()
    assert lock_path.read_bytes() == b"\0" + ident.encode("utf-8")


def test_write_lock_holder_is_best_effort_on_unicode_error(monkeypatch):
    """Regression #1435: holder-write failures must not block lock acquisition."""

    class UnicodeFailingLock:
        def seek(self, _offset):
            pass

        def truncate(self, _size):
            pass

        def write(self, _data):
            raise UnicodeEncodeError("cp1252", "北", 0, 1, "not representable")

        def flush(self):
            pass

    monkeypatch.setattr(sys, "argv", ["mempalace", "mine", "北"])
    _write_lock_holder(UnicodeFailingLock())


def test_lock_holder_identity_persists_across_release(tmp_path, monkeypatch):
    """The holder line is overwritten by each new acquirer, not appended.

    Without explicit truncate the lock file would accumulate lines across
    runs and grow without bound. Verify that re-acquire keeps the body
    bounded.
    """
    # ``os.path.expanduser("~")`` reads HOME on POSIX but USERPROFILE on
    # Windows; setting both makes the ``~/.mempalace/locks`` lookup land
    # under ``tmp_path`` regardless of platform.
    _isolate_home(monkeypatch, tmp_path)
    palace = str(tmp_path / "palace")
    for _ in range(5):
        with mine_palace_lock(palace):
            pass

    # Locate the lock file. The key derivation is internal but we can find
    # it by scanning the mempalace locks dir for mine_palace_*.lock entries.
    lock_dir = tmp_path / ".mempalace" / "locks"
    lock_files = list(lock_dir.glob("mine_palace_*.lock"))
    assert lock_files, "expected the palace lock file to exist after acquire/release"
    # Read as bytes so the byte-0 sentinel (\x00) is preserved without
    # decode quirks; the bound is on the file size, not its line count.
    body = lock_files[0].read_bytes()
    # Body is byte-0 sentinel + identity (no trailing accumulation).
    # Identity is ``f"{pid} {sys.argv[:3]}"``; cap at a generous bound that
    # still rules out unbounded growth across the 5 re-acquires.
    assert len(body) < 1024, f"lock body must not grow across re-acquires; got {len(body)} bytes"


def test_mine_global_lock_is_alias_for_back_compat(tmp_path, monkeypatch):
    """Old callers of `mine_global_lock` should still work."""
    _isolate_home(monkeypatch, tmp_path)
    assert mine_global_lock is mine_palace_lock
    with mine_global_lock(str(tmp_path / "palace")):
        pass  # the alias accepts the same palace_path argument


def test_holder_set_not_orphaned_by_interrupt_after_mark_held(tmp_path, monkeypatch):
    """An async interrupt right after the hold is recorded must not leave the
    palace key stranded in the process-wide holder set.

    ``_mark_held`` sits inside the ``try`` whose ``finally`` runs
    ``_mark_released``, so the two are paired on every exit. If ``_mark_held``
    ran before the ``try``, a ``KeyboardInterrupt``/signal landing in the gap
    would strand the key: the outer ``finally`` still frees the flock, so
    ``_held_by_this_process`` would report a hold the OS lock no longer backs,
    and the next re-entrant acquire in this process would pass through and
    write without the flock (two concurrent writers into one palace).
    """
    _isolate_home(monkeypatch, tmp_path)
    palace = str(tmp_path / "palace")

    before = set(palace_mod._palace_lock_keys)

    # Model the interrupt: run the real _mark_held (records the hold), then
    # raise, as a signal arriving at that instant would.
    real_mark_held = palace_mod._mark_held

    def _mark_then_interrupt(lock_key):
        real_mark_held(lock_key)
        raise KeyboardInterrupt

    palace_mod._mark_held = _mark_then_interrupt
    try:
        with pytest.raises(KeyboardInterrupt):
            with mine_palace_lock(palace):
                pass
    finally:
        # Restore by hand (not monkeypatch.setattr, which unpatches only at
        # teardown) so the reuse check below calls the real _mark_held.
        palace_mod._mark_held = real_mark_held

    assert set(palace_mod._palace_lock_keys) == before, (
        "palace key was stranded in the holder set after an interrupt: "
        "the in-memory hold outlived the flock"
    )
    # The flock was freed and no stale hold remains, so the lock is reusable.
    with mine_palace_lock(palace):
        pass


# ---------------------------------------------------------------------------
# The lock beside the palace — writers that do not share a HOME (#2741)
# ---------------------------------------------------------------------------


def _release_fifo(fifo) -> None:
    """Release a reader blocked opening ``fifo``, without ever blocking here."""
    os.chmod(fifo, 0o644)
    try:
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
    except OSError:
        pass  # ENXIO: no reader is blocked on it


def _wait_for(flag: str) -> None:
    for _ in range(500):
        if os.path.exists(flag):
            return
        time.sleep(0.01)
    raise AssertionError("holder failed to acquire lock in time")


def _hold_legacy_lock_only(palace_path: str, ready_flag: str, release_flag: str) -> int:
    """Hold the lock the way versions before the palace-side lock do: ``~`` only."""
    palace_mod._palace_side_lock_path = lambda _palace_path: None
    return _hold_lock(palace_path, ready_flag, release_flag)


def _start_holder(target, palace: str, tmp_path):
    ready = str(tmp_path / "ready")
    release = str(tmp_path / "release")
    holder = _get_mp_context().Process(target=target, args=(palace, ready, release))
    holder.start()
    _wait_for(ready)
    return holder, release


def _stop_holder(holder, release: str) -> None:
    open(release, "w").close()
    holder.join(timeout=5)
    assert holder.exitcode == 0


def test_writer_under_another_home_is_refused(tmp_path, monkeypatch):
    """A second writer whose HOME differs from the holder's must still be refused.

    The ``~/.mempalace/locks`` lock alone is per-HOME, so a process started
    with another HOME (a service account, a container, a profile manager)
    took its own lease on the same palace and wrote beside the holder.
    """
    palace = str(tmp_path / "palace")
    os.makedirs(palace)
    _isolate_home(monkeypatch, tmp_path / "home-a")
    holder, release = _start_holder(_hold_lock, palace, tmp_path)
    try:
        _isolate_home(monkeypatch, tmp_path / "home-b")
        with pytest.raises(MineAlreadyRunning):
            with mine_palace_lock(palace):
                pytest.fail("a writer under another HOME must not acquire a held palace")
    finally:
        _stop_holder(holder, release)


def test_holder_of_the_legacy_lock_only_still_excludes(tmp_path, monkeypatch):
    """During the upgrade window an older version holds only the ``~`` lock."""
    _isolate_home(monkeypatch, tmp_path)
    palace = str(tmp_path / "palace")
    os.makedirs(palace)
    holder, release = _start_holder(_hold_legacy_lock_only, palace, tmp_path)
    try:
        with pytest.raises(MineAlreadyRunning):
            with mine_palace_lock(palace):
                pytest.fail("the legacy lock alone must still exclude a new writer")
        # The refusal released the palace-side lock it had already taken.
        lock_path = palace_mod._palace_side_lock_path(palace)
        with open(lock_path, "r+b") as lock_file:
            palace_mod._lock_or_raise(lock_file, palace)
            palace_mod._unlock(lock_file)
    finally:
        _stop_holder(holder, release)


def test_palace_side_lock_sits_beside_the_palace(tmp_path, monkeypatch):
    """The lock must not live inside the palace directory.

    ``migrate`` and ``repair --in-place`` rename the palace directory while
    holding the lock. A lock inside would leave with the old directory, and on
    Windows its open handle would make that rename fail.
    """
    _isolate_home(monkeypatch, tmp_path / "home")
    palace = tmp_path / "palace"
    palace.mkdir()
    aside = tmp_path / "palace.aside"
    with mine_palace_lock(str(palace)):
        assert (tmp_path / ".palace.mempalace.lock").is_file()
        os.rename(palace, aside)
        palace.mkdir()
        assert os.listdir(aside) == []
    assert os.listdir(palace) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes")
def test_unwritable_parent_falls_back_to_the_legacy_lock(tmp_path, monkeypatch, caplog):
    _isolate_home(monkeypatch, tmp_path / "home")
    parent = tmp_path / "ro"
    palace = parent / "palace"
    palace.mkdir(parents=True)
    parent.chmod(0o555)
    try:
        with caplog.at_level("WARNING", logger="mempalace.palace"):
            for _ in range(2):
                with mine_palace_lock(str(palace)):
                    pass
        warnings = [r for r in caplog.records if "Cannot use the writer lock" in r.getMessage()]
        assert len(warnings) == 1, "the fallback should warn once per palace, not per write"
        assert not (parent / ".palace.mempalace.lock").exists()
        assert list((tmp_path / "home" / ".mempalace" / "locks").glob("mine_palace_*.lock"))
        # The fallback still excludes a second writer that shares this HOME.
        holder, release = _start_holder(_hold_lock, str(palace), tmp_path)
        try:
            with pytest.raises(MineAlreadyRunning):
                with mine_palace_lock(str(palace)):
                    pytest.fail("the ~ lock must still exclude when the parent is read-only")
        finally:
            _stop_holder(holder, release)
    finally:
        parent.chmod(0o755)


@pytest.mark.skipif(os.name == "nt", reason="flock on a read-only descriptor is POSIX")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes")
def test_palace_side_lock_this_process_cannot_write_still_excludes(tmp_path, monkeypatch):
    """A lock file created by another user is opened read-only and still contended."""
    palace = str(tmp_path / "palace")
    os.makedirs(palace)
    lock_path = palace_mod._palace_side_lock_path(palace)
    open(lock_path, "wb").close()
    os.chmod(lock_path, 0o444)
    _isolate_home(monkeypatch, tmp_path / "home-a")
    holder, release = _start_holder(_hold_lock, palace, tmp_path)
    try:
        _isolate_home(monkeypatch, tmp_path / "home-b")
        with pytest.raises(MineAlreadyRunning):
            with mine_palace_lock(palace):
                pytest.fail("a read-only palace-side lock must still exclude")
    finally:
        _stop_holder(holder, release)


@pytest.mark.parametrize(
    "link",
    [
        pytest.param(
            "symlink",
            marks=pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows"),
        ),
        "hardlink",
    ],
)
def test_palace_side_lock_never_writes_through_a_link(tmp_path, monkeypatch, link):
    """A link at the lock's name must not let the holder record overwrite its target.

    The lock beside the palace lives in a directory MemPalace does not own.
    """
    _isolate_home(monkeypatch, tmp_path / "home")
    palace = tmp_path / "palace"
    palace.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"keep me")
    lock_path = tmp_path / ".palace.mempalace.lock"
    if link == "symlink":
        os.symlink(victim, lock_path)
    else:
        os.link(victim, lock_path)
    with mine_palace_lock(str(palace)):
        pass
    assert victim.read_bytes() == b"keep me"
    assert list((tmp_path / "home" / ".mempalace" / "locks").glob("mine_palace_*.lock"))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes")
def test_fifo_beside_the_palace_falls_back_instead_of_hanging(tmp_path, monkeypatch):
    """A read-only FIFO at the lock's name must not block the writer."""
    _isolate_home(monkeypatch, tmp_path / "home")
    palace = tmp_path / "palace"
    palace.mkdir()
    fifo = tmp_path / ".palace.mempalace.lock"
    os.mkfifo(fifo, 0o444)
    errors = []

    def _acquire():
        try:
            with mine_palace_lock(str(palace)):
                pass
        except BaseException as exc:  # reported below, never lost in the thread
            errors.append(exc)

    worker = threading.Thread(target=_acquire, daemon=True)
    worker.start()
    worker.join(timeout=10)
    if worker.is_alive():
        _release_fifo(fifo)
        worker.join(timeout=10)
        pytest.fail("a FIFO at the palace-side lock name hung the writer")
    if errors:
        raise errors[0]
    assert list((tmp_path / "home" / ".mempalace" / "locks").glob("mine_palace_*.lock"))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes")
def test_unwritable_legacy_lock_raises_instead_of_hanging(tmp_path):
    """The ``~`` lock keeps its old open: a file it cannot write raises, as before."""
    fifo = tmp_path / "mine_palace_deadbeefdeadbeef.lock"
    os.mkfifo(fifo, 0o444)
    outcome = []

    def _open():
        try:
            palace_mod._open_lock_file(str(fifo), 0o600).close()
            outcome.append("opened")
        except PermissionError:
            outcome.append("PermissionError")

    worker = threading.Thread(target=_open, daemon=True)
    worker.start()
    worker.join(timeout=10)
    if worker.is_alive():
        _release_fifo(fifo)
        worker.join(timeout=10)
        pytest.fail("an unwritable FIFO at the ~ lock name hung the open")
    assert outcome == ["PermissionError"]


def test_holder_record_read_is_bounded(tmp_path):
    """A huge file at the lock's name must not be read whole on contention."""
    lock_path = tmp_path / ".palace.mempalace.lock"
    lock_path.write_bytes(b"\0" + b"7 " + b"x" * (1024 * 1024))
    with open(lock_path, "rb") as lock_file:
        holder = palace_mod._read_lock_holder(lock_file)
    assert holder.startswith("PID 7")
    assert len(holder) <= palace_mod._LOCK_HOLDER_MAX_BYTES + 32


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="needs O_NOFOLLOW")
def test_palace_side_open_refuses_a_symlink_without_the_islink_check(tmp_path, monkeypatch):
    """A symlink swapped in after the ``islink`` check is still refused by the open."""
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"keep me")
    lock_path = tmp_path / ".palace.mempalace.lock"
    os.symlink(victim, lock_path)
    monkeypatch.setattr(os.path, "islink", lambda _path: False)
    with pytest.raises(OSError):
        palace_mod._open_lock_file(str(lock_path), 0o644, refuse_links=True)
    assert victim.read_bytes() == b"keep me"


@pytest.mark.skipif(os.name == "nt", reason="creating links needs privileges on Windows")
def test_symlinked_legacy_lock_file_still_works(tmp_path, monkeypatch):
    """Only the lock beside the palace refuses links; the ``~`` lock is unchanged."""
    _isolate_home(monkeypatch, tmp_path / "home")
    palace = str(tmp_path / "palace")
    os.makedirs(palace)
    lock_dir = tmp_path / "home" / ".mempalace" / "locks"
    lock_dir.mkdir(parents=True)
    target = tmp_path / "elsewhere.lock"
    target.write_bytes(b"")
    # Fork: the ~ lock is keyed by the palace directory's identity, not its path.
    key = lock_digest(capture_palace_identity(palace).key)
    os.symlink(target, lock_dir / f"mine_palace_{key}.lock")
    with mine_palace_lock(palace):
        pass
    assert str(os.getpid()).encode() in target.read_bytes()
    # The holder takes only the ~ lock, so the refusal below can come from it alone.
    holder, release = _start_holder(_hold_legacy_lock_only, palace, tmp_path)
    try:
        with pytest.raises(MineAlreadyRunning):
            with mine_palace_lock(palace):
                pytest.fail("a symlinked ~ lock file must still exclude")
    finally:
        _stop_holder(holder, release)


# ---------------------------------------------------------------------------
# reap_stale_mine_locks — orphaned per-source-file lock garbage collection
# ---------------------------------------------------------------------------
#
# mine_lock's own finally-block cleanup (_cleanup_mine_lock_file) only runs
# for the specific lock a process just released, and only if that process
# reaches its own finally block at all. A process killed abruptly (SIGKILL,
# force-quit, host crash) never runs it, and nothing else in the codebase
# later revisits that lock file — it orphans permanently. One long-lived
# installation was found with 5,636 such orphaned lock files, the oldest
# several months old, none held by any live process. These tests cover the
# reaper added to reclaim them safely.


def _hold_source_lock(source_file: str, ready_flag: str, release_flag: str) -> int:
    """Acquire mine_lock(source_file), signal readiness, wait for release.

    Runs in a child process for true cross-process locking semantics,
    mirroring _hold_lock above but for the per-source-file mine_lock
    rather than the per-palace mine_palace_lock.
    """
    with mine_lock(source_file):
        open(ready_flag, "w").close()
        for _ in range(500):
            if os.path.exists(release_flag):
                return 0
            time.sleep(0.01)
        return 0


def test_reap_removes_stale_unlocked_lock(tmp_path, monkeypatch):
    """A lock file that's old and held by nobody is safe to remove."""
    _isolate_home(monkeypatch, tmp_path)
    lock_dir = tmp_path / ".mempalace" / "locks"
    lock_dir.mkdir(parents=True)
    stale = lock_dir / "0000000000000000.lock"
    stale.write_bytes(b"")
    old_time = time.time() - 7200  # 2h old, past the default 1h threshold
    os.utime(stale, (old_time, old_time))

    reaped, skipped = reap_stale_mine_locks(min_age_seconds=3600)

    assert reaped == 1
    assert skipped == 0
    assert not stale.exists()


def test_reap_leaves_recently_touched_lock_alone(tmp_path, monkeypatch):
    """A lock younger than the age threshold is left alone even if unheld.

    The flock check is what makes removal *safe*; the age threshold exists
    only to avoid racing a lock that was just released and may still be
    mid-rendezvous with a waiter on the same pathname.
    """
    _isolate_home(monkeypatch, tmp_path)
    lock_dir = tmp_path / ".mempalace" / "locks"
    lock_dir.mkdir(parents=True)
    fresh = lock_dir / "1111111111111111.lock"
    fresh.write_bytes(b"")  # mtime is "now" — well under the threshold

    reaped, skipped = reap_stale_mine_locks(min_age_seconds=3600)

    assert reaped == 0
    assert fresh.exists()


def test_reap_never_removes_a_lock_held_by_another_process(tmp_path, monkeypatch):
    """The core safety property: a lock genuinely held by a live process,
    however old it looks by mtime, is never removed — the age threshold is
    a courtesy throttle, the flock check is the actual safety mechanism."""
    _isolate_home(monkeypatch, tmp_path)
    source_file = str(tmp_path / "some_source.py")
    ready = str(tmp_path / "ready")
    release = str(tmp_path / "release")

    ctx = _get_mp_context()
    holder = ctx.Process(target=_hold_source_lock, args=(source_file, ready, release))
    holder.start()
    try:
        for _ in range(500):
            if os.path.exists(ready):
                break
            time.sleep(0.01)
        assert os.path.exists(ready), "holder failed to acquire lock in time"

        lock_dir = tmp_path / ".mempalace" / "locks"
        lock_files = list(lock_dir.glob("*.lock"))
        assert lock_files, "expected the held lock file to exist"
        # Backdate mtime so it would be a reap candidate by age alone —
        # the flock held by the child process must still protect it.
        old_time = time.time() - 7200
        os.utime(lock_files[0], (old_time, old_time))

        reaped, skipped = reap_stale_mine_locks(min_age_seconds=3600)

        assert reaped == 0
        assert skipped == 1
        assert lock_files[0].exists(), "a held lock must never be removed by the reaper"
    finally:
        open(release, "w").close()
        holder.join(timeout=5)
        assert holder.exitcode == 0


def test_reap_skips_mine_palace_prefixed_locks(tmp_path, monkeypatch):
    """mine_palace_*.lock belongs to the newer per-palace lock (mine_palace_lock)
    with its own lifecycle and holder tracking — this reaper targets only the
    per-source-file locks mine_lock creates, and must not touch those."""
    _isolate_home(monkeypatch, tmp_path)
    lock_dir = tmp_path / ".mempalace" / "locks"
    lock_dir.mkdir(parents=True)
    palace_lock = lock_dir / "mine_palace_deadbeefdeadbeef.lock"
    palace_lock.write_bytes(b"")
    old_time = time.time() - 7200
    os.utime(palace_lock, (old_time, old_time))

    reaped, skipped = reap_stale_mine_locks(min_age_seconds=3600)

    assert reaped == 0
    assert palace_lock.exists()


def test_reap_missing_lock_dir_is_a_noop(tmp_path, monkeypatch):
    """No ~/.mempalace/locks directory yet (fresh install) must not raise."""
    _isolate_home(monkeypatch, tmp_path)
    reaped, skipped = reap_stale_mine_locks()
    assert (reaped, skipped) == (0, 0)


def test_maybe_reap_is_throttled(tmp_path, monkeypatch):
    """The opportunistic call site runs at most once per interval — a stale
    lock created between two rapid-fire mine_lock calls must survive the
    second call because the reap itself was skipped, not because reaping
    failed."""
    _isolate_home(monkeypatch, tmp_path)
    monkeypatch.setattr(palace_mod, "_LOCK_REAP_INTERVAL_SECONDS", 3600)

    with mine_lock(str(tmp_path / "a.py")):
        pass  # first call: no marker exists yet, this call creates it

    lock_dir = tmp_path / ".mempalace" / "locks"
    stale = lock_dir / "2222222222222222.lock"
    stale.write_bytes(b"")
    old_time = time.time() - 7200
    os.utime(stale, (old_time, old_time))

    with mine_lock(str(tmp_path / "b.py")):
        pass  # second call: marker is fresh, reap should be skipped this time

    assert stale.exists(), "reap should have been throttled on the second mine_lock call"
