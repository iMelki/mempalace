# Loaded into mempalace.palace via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.palace":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.palace")


class MineAlreadyRunning(RuntimeError):
    """Raised when another `mempalace mine` already holds the per-palace lock."""


class MineFileErrors(RuntimeError):
    """Raised at the end of a mine when one or more files could not be filed.

    The mine finished its loop and printed its summary. Each failed file kept
    whatever drawers it had and is retried by the next mine, but the run is
    not a success, and no caller may report it as one.
    """

    def __init__(self, failed_files: list[str], total_files: int) -> None:
        if not failed_files:
            raise ValueError("MineFileErrors requires at least one failed file")
        super().__init__(
            f"{len(failed_files)} of {total_files} file(s) failed to mine; "
            "per-file errors went to stderr (the server's stderr over MCP, the "
            "terminal on the CLI), and the next mine retries them"
        )
        self.failed_files: tuple[str, ...] = tuple(failed_files)
        self.total_files = total_files


def print_files_failed(failed_files: list) -> None:
    """Add the failed-file count to a mine summary; nothing when none failed."""
    if failed_files:
        print(
            f"  Files failed: {len(failed_files)} (not mined; per-file errors went to "
            "stderr, retried on the next mine)"
        )


def raise_if_files_failed(failed_files: list, total_files: int) -> None:
    """End a mine that could not file every file with :class:`MineFileErrors`."""
    if failed_files:
        raise MineFileErrors(failed_files, total_files)


class MineValidationError(RuntimeError):
    """Raised at end of mine when PRAGMA quick_check on the palace reports errors."""

    def __init__(self, palace_path: str, errors: list[str]) -> None:
        if not errors:
            raise ValueError("MineValidationError requires at least one error string")
        if not palace_path:
            raise ValueError("MineValidationError requires a non-empty palace_path")
        # Name the SQLite that produced the verdict: a build that cannot detect a given FTS5
        # fault reports the same "clean" as one that can. The CLI handler
        # renders the abort banner, which carries the version; the MCP `mine`
        # tool and the daemon's job runner render this message instead, so it
        # belongs in the message.
        super().__init__(
            f"FTS5/SQLite quick_check failed: {len(errors)} issue(s) "
            f"(SQLite {sqlite3.sqlite_version})"
        )
        self.palace_path = palace_path
        # Freeze the forensic snapshot so handlers cannot mutate it.
        self.errors: tuple[str, ...] = tuple(errors)


def _validate_palace_fts5_after_mine(
    palace_path: str, *, writes_since: Optional[int] = None
) -> None:
    """Raise MineValidationError if PRAGMA quick_check reports any error after a mine.

    ``writes_since`` is :func:`palace_write_serial` read before the mine's
    first write. When nothing was written since, the check is skipped: a mine
    that filed, purged and registered nothing left the database as it found
    it, and on a 1M-drawer palace the full quick_check costs ~40 s warm, most
    of a no-op mine. ``None`` always checks.

    Reuses the same primitive that `cmd_repair` already runs as preflight so the
    operator sees the same recovery banner regardless of which command surfaces
    the bug.

    An isolated FTS5 inverted-index corruption (the common case after a
    killed-mid-write mine) is auto-healed in place first via the same
    `maybe_autoheal_fts5_index` rebuild `cmd_repair` already runs as its own
    preflight step — so a normal `mine` self-heals the recoverable case
    instead of forcing the operator to run `mempalace repair` by hand for a
    derived index. Nothing re-files afterwards on this path, so the heal is the
    last word here: it checks the content table against `embedding_metadata`
    before rebuilding from it, and declines when it cannot.
    """
    if writes_since is not None and palace_write_serial() == writes_since:
        return
    if resolve_backend_name(palace_path) != "chroma":
        return

    # Defer-import: keeps the repair module graph out of mine's hot import path.
    from ..repair import _close_chroma_handles, maybe_autoheal_fts5_index, sqlite_integrity_errors

    # Pass the live singleton so the writer's cached PersistentClient actually
    # gets closed and WAL flushes before the read-only sqlite3 re-open.
    # A transient ChromaBackend (the default) would only clear its own empty
    # `_clients` dict and leave _DEFAULT_BACKEND's live handle in place,
    # which on Windows keeps the sqlite file mmap'd.
    _close_chroma_handles(palace_path, backend=_DEFAULT_BACKEND)

    errors = sqlite_integrity_errors(palace_path)
    if errors:
        # Not the default print: this runs inside the MCP server process too
        # (mcp_server.tool_mine -> miner.mine), where stdout is the JSON-RPC
        # transport -- a stray print() here would corrupt the protocol stream
        # and crash the connection.
        #
        # warning, not info: this module logs through the `mempalace.palace`
        # logger, which sets no level of its own, and nothing configures logging
        # on the `mempalace mine` path -- so root keeps its default and info
        # records are dropped. Every message this call can emit describes a palace whose
        # quick_check already failed -- a rebuild being attempted, refused, or
        # completed against the operator's data -- so warning is both the level
        # that survives and the level that fits.
        errors = maybe_autoheal_fts5_index(palace_path, errors, progress=logger.warning)
    if errors:
        raise MineValidationError(palace_path, errors)


def palace_write_serial() -> int:
    """A counter that moves whenever this process writes to a Chroma palace.

    A miner reads it before its first write and hands it to
    :func:`_validate_palace_fts5_after_mine` as ``writes_since``.
    """
    from ..backends.chroma import chroma_write_serial

    return chroma_write_serial()


# Process-wide record of palaces this PROCESS already holds the lock for. Used
# by `mine_palace_lock` to short-circuit re-entrant acquisition from the same
# process (e.g. miner.mine() acquires the outer lock then calls
# ChromaCollection.upsert which now also tries to acquire). Without this guard
# the inner call would block on its own outer flock (Linux fcntl locks are per
# open file description, so a second open of the lock file from the same process
# is a distinct lock and self-conflicts / EWOULDBLOCKs).
#
# This MUST be process-wide, not thread-local: the MCP HTTP transport
# (ThreadingHTTPServer) acquires the long-lived writer-lease on one thread
# (`mcp_server._acquire_mcp_writer_lock`) but dispatches each write request on a
# different worker thread. A thread-local guard makes those handlers fail to see
# the process-held lease, re-acquire the flock, and self-conflict
# ("palace ... is held by PID <self>"). flock is per-process and HTTP writes are
# serialized by ``_HTTP_REQUEST_LOCK``'s exclusive side, so the process is the
# correct re-entrancy boundary even though palace reads may overlap.
#
# The holder set is tagged with ``pid`` so that a forked child does NOT inherit
# re-entrant credit from its parent: the OS-level flock IS NOT inherited as a
# "we hold it" semantically — the child must reacquire. The pid check clears
# stale state so a forked child correctly hits the fcntl path. Access is guarded
# by ``_palace_lock_guard`` because the set is now shared across threads.
#
# Fork safety: ``_palace_lock_guard`` is a real ``threading.Lock``, so a child
# forked while another thread held it would inherit it locked (the holder thread
# does not exist in the child) and deadlock on the next acquire. An at-fork
# handler (registered below) replaces the guard with a fresh unlocked lock and
# clears state in the child, which must reacquire the flock anyway.
_palace_lock_guard = threading.Lock()
_palace_lock_pid = None
_palace_lock_keys = set()


def _reset_palace_lock_state_after_fork() -> None:
    """Reset lock state in a forked child to avoid an inherited-locked deadlock."""
    global _palace_lock_guard, _palace_lock_pid, _palace_lock_keys
    _palace_lock_guard = threading.Lock()
    _palace_lock_keys = set()
    _palace_lock_pid = os.getpid()


# Availability: Unix (no-op elsewhere — Windows has no fork()).
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_palace_lock_state_after_fork)


def _holder_keys_locked():
    """Return the process-wide held-key set, refreshing after fork.

    Caller MUST hold ``_palace_lock_guard``.
    """
    global _palace_lock_pid, _palace_lock_keys
    current_pid = os.getpid()
    if _palace_lock_pid != current_pid:
        _palace_lock_keys = set()
        _palace_lock_pid = current_pid
    return _palace_lock_keys


def _held_by_this_process(lock_key: str) -> bool:
    """Return True if this process already holds ``mine_palace_lock`` for ``lock_key``."""
    with _palace_lock_guard:
        return lock_key in _holder_keys_locked()


def _mark_held(lock_key: str) -> None:
    with _palace_lock_guard:
        _holder_keys_locked().add(lock_key)


def _mark_released(lock_key: str) -> None:
    with _palace_lock_guard:
        _holder_keys_locked().discard(lock_key)


def _format_lock_holder(content: str) -> str:
    """Render a lock-file body as 'PID N (cmdline)' for diagnostic messages."""
    parts = content.split(maxsplit=1)
    if not parts or not parts[0].isdigit():
        return "another writer (identity not recorded)"
    pid = parts[0]
    if len(parts) > 1 and parts[1].strip():
        return f"PID {pid} ({parts[1].strip()})"
    return f"PID {pid}"


# Byte 0 of the lock file is reserved as the OS lock sentinel.
# Holder identity is written from byte 1 onward so contenders can read
# the identity without colliding with byte 0 (Windows msvcrt.locking
# blocks both reads and writes on the locked byte).
_LOCK_SENTINEL_BYTES = 1
# A holder record is a PID and a short command line. The read is capped
# because the lock beside the palace can be any file someone left there.
_LOCK_HOLDER_MAX_BYTES = 4096


def _read_lock_holder(lock_file) -> str:
    """Read the prior holder's identity from the lock-file body, best-effort."""
    try:
        lock_file.seek(_LOCK_SENTINEL_BYTES)
        content = lock_file.read(_LOCK_HOLDER_MAX_BYTES)
        if isinstance(content, bytes):
            content = content.decode("utf-8", errors="replace")
        content = content.strip()
    except OSError:
        return "another writer (identity not recorded)"
    if not content:
        return "another writer (identity not recorded)"
    return _format_lock_holder(content)


def _write_lock_holder(lock_file) -> None:
    """Record this process's identity in the lock-file body. Best-effort.

    Writes from byte 1 onward; byte 0 is the lock sentinel and must not
    be touched after acquire (truncating it on Windows can interact
    badly with the active byte-range lock).
    """
    try:
        ident = f"{os.getpid()} {' '.join(sys.argv[:3])}".strip()
        ident_bytes = ident.encode("utf-8")
        lock_file.seek(_LOCK_SENTINEL_BYTES)
        lock_file.truncate(_LOCK_SENTINEL_BYTES + len(ident_bytes))
        # The lock file is unbuffered, so write until every byte is out.
        view = memoryview(ident_bytes)
        while view:
            written = lock_file.write(view)
            if not written:
                break
            view = view[written:]
        lock_file.flush()
    except (OSError, UnicodeError):
        pass


def _palace_side_lock_path(palace_path: str) -> Optional[str]:
    """Path of the writer lock kept beside the palace, or None if it has none.

    The lock sits next to the palace directory, not inside it. ``migrate``
    swaps the palace directory and ``repair --mode rebuild --in-place``
    renames it, both while holding this lock. A lock file inside would leave
    with the old directory on POSIX, so the new palace at the same path would
    be unguarded, and on Windows its open handle would make the rename fail.
    """
    resolved = paths.canonical_palace_path(palace_path)
    parent, name = os.path.split(resolved)
    if not name:
        return None
    return os.path.join(parent, f".{name}.mempalace.lock")


def _open_lock_file(lock_path: str, mode: int, *, refuse_links: bool = False):
    """Open ``lock_path`` for locking, creating it with ``mode`` if missing.

    The file is opened r+ so the prior holder's identity can be read for
    failure diagnostics and our own written. "w" truncates and erases the
    prior holder. "a+" puts the position at EOF, which on Windows breaks
    ``msvcrt.locking`` (it locks 1 byte at the *current* position, so two
    contenders end up locking different bytes and silently both acquire —
    observed as Windows-CI lock test failures).

    On POSIX a lock beside the palace that this process cannot write (one
    created by another user) is opened read-only instead: ``flock`` locks any open file, so that
    process still contends for the lock, it just records no identity.

    ``refuse_links`` is for the lock beside the palace, which sits in a
    directory MemPalace does not own: the open never follows a symlink and
    refuses anything but a regular file with one link. Otherwise the holder
    record written after locking would overwrite whatever file the name
    pointed at.
    """
    import io
    import stat

    flags = getattr(os, "O_BINARY", 0)
    if refuse_links:
        if os.path.islink(lock_path):
            # Windows has no O_NOFOLLOW; on POSIX the flag below is the guard.
            raise OSError(f"lock file {lock_path} is a symlink")
        # O_NONBLOCK so a FIFO at the name cannot hang the open before the
        # regular-file check below rejects it.
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    # Each os.open is the last statement before the try that closes its fd.
    file_mode = "r+"
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | flags, mode)
    except PermissionError:
        # Only the lock beside the palace can belong to another user.
        if os.name == "nt" or not refuse_links:
            raise
        file_mode = "r"
        fd = os.open(lock_path, os.O_RDONLY | flags)
    try:
        if refuse_links:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise OSError(f"lock file {lock_path} is not a regular file with one link")
        # Unbuffered FileIO: it never closes a descriptor it was handed when
        # it fails, so the close below cannot hit a reused descriptor.
        return io.FileIO(fd, file_mode)
    except BaseException:
        os.close(fd)
        raise


def _lock_or_raise(lock_file, resolved: str) -> None:
    """Take the non-blocking lock on byte 0, or raise MineAlreadyRunning."""
    # Lock byte 0 explicitly. msvcrt.locking is byte-position dependent;
    # fcntl.flock is whole-file but the seek is harmless there.
    lock_file.seek(0)
    if os.name == "nt":
        import msvcrt

        try:
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            holder = _read_lock_holder(lock_file)
            raise MineAlreadyRunning(
                f"palace {resolved} is held by {holder}; "
                "wait for it to finish or stop the holder before retrying"
            ) from exc
    import fcntl

    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        holder = _read_lock_holder(lock_file)
        raise MineAlreadyRunning(
            f"palace {resolved} is held by {holder}; "
            "wait for it to finish or stop the holder before retrying"
        ) from exc


def _unlock(lock_file) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            # Match the lock region: byte 0.
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file, fcntl.LOCK_UN)
    except Exception:
        pass


def _hold_lock_file(
    stack, lock_path: str, resolved: str, mode: int, *, refuse_links: bool = False
) -> None:
    """Open, lock and record ourselves in ``lock_path``; release via ``stack``."""
    lock_file = _open_lock_file(lock_path, mode, refuse_links=refuse_links)
    stack.callback(lock_file.close)
    _lock_or_raise(lock_file, resolved)
    stack.callback(_unlock, lock_file)
    # Record our own identity for any later contender's diagnostic message.
    _write_lock_holder(lock_file)


def _hold_palace_side_lock(stack, palace_path: str, resolved: str) -> None:
    """Hold the lock beside the palace, or warn once and hold nothing.

    Raises MineAlreadyRunning when another writer holds it. Any other failure
    (a read-only parent, a palace at a filesystem root) leaves only the lock
    under ``~/.mempalace/locks``, which is what every writer used before.
    """
    lock_path = _palace_side_lock_path(palace_path)
    try:
        if lock_path is None:
            raise OSError(f"palace {resolved} has no parent directory")
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        # 0644, not 0600: another user that can write this palace must be
        # able to open the lock to contend for it.
        _hold_lock_file(stack, lock_path, resolved, 0o644, refuse_links=True)
    except MineAlreadyRunning:
        raise
    except OSError as exc:
        from .._once import first_time

        # Once per palace, not on every write.
        if first_time("palace-lock", "palace-side-unusable", resolved):
            logger.warning(
                "Cannot use the writer lock beside palace %s (%s); falling back to "
                "the lock under ~/.mempalace/locks, which only excludes writers "
                "that share this HOME",
                resolved,
                exc,
            )


class PalaceNotFound(FileNotFoundError):
    """Raised when a writer that must not create a palace is pointed at a missing one."""


def _capture_lock_identity(palace_path, *, create: bool) -> "PalaceIdentity":
    """Resolve ``palace_path`` once into the identity the write lock is keyed on."""
    if isinstance(palace_path, PalaceIdentity):
        identity = palace_path
    else:
        try:
            identity = capture_palace_identity(palace_path)
        except FileNotFoundError as exc:
            if not create:
                raise PalaceNotFound(f"no palace found at {palace_path}") from exc
            # Not there yet: it is created below, but only on a filesystem that can name it.
            require_file_ids_under(palace_path)
            identity = capture_palace_identity(palace_path, create=True)
    identity.require_file_id()  # refuse before any lock file exists
    return identity


@contextlib.contextmanager
def mine_palace_lock(palace_path, *, create: bool = True):
    """Per-palace non-blocking lock around the full `mine` pipeline.

    The per-file `mine_lock` only protects delete+insert interleave for a
    single source; it does not prevent N copies of `mempalace mine <dir>`
    from being spawned concurrently by hooks. When that happens, each copy
    drives ChromaDB HNSW inserts in parallel against the same palace,
    which (combined with chromadb's multi-threaded ParallelFor) can
    corrupt the HNSW graph and produce sparse link_lists.bin blowups.

    Two lock files are held, in this order:

    1. ``<parent>/.<name>.mempalace.lock``, beside the palace directory.
       Every process that writes the palace contends for it, whatever its
       ``HOME``, so a writer with a different ``HOME`` is refused instead of
       becoming a second writer. If it cannot be used, a warning is logged
       and only the second lock is held.
    2. ``~/.mempalace/locks/mine_palace_<key>.lock``.

    The ``~`` lock file (and this process's re-entrancy record) is keyed by
    the palace directory's file identity, ``(st_dev, st_ino)``, so mines
    against *different* palaces can still run in parallel; we only serialize
    writes into the same palace, which is the correctness boundary.

    A path string is not a safe key: `normcase` follows the operating system,
    not the volume, so it would merge two directories that differ only in case
    on a case-sensitive Windows directory and split one directory on a
    case-insensitive POSIX volume. Every spelling of one directory (relative,
    absolute, a symlink or junction, a case variant on a case-insensitive
    volume) has one file identity, so they all contend for one lock.

    A filesystem that reports no inode (``st_ino == 0``) cannot prove which
    directory it is, so a writer is refused there with ``PalaceIdentityError``.
    A path that does not exist yet is created first, because the lock must name a
    directory, but only on this explicit create path (``create=True``, the default,
    used by the miners). With ``create=False`` a missing palace is refused with
    :class:`PalaceNotFound` before any directory or lock file exists.

    Non-blocking: if another `mine` is already writing to this palace,
    raise MineAlreadyRunning so the caller can exit cleanly instead of
    piling up as a waiting worker.

    Re-entrant: if the current process already holds the lock for the same
    palace, the context manager passes through without re-acquiring. This
    lets ChromaCollection write methods (which acquire the lock themselves
    to protect MCP/direct callers) compose with miner.mine() (which holds
    the outer lock for the entire mine pipeline) without self-deadlock, and
    lets the threaded MCP HTTP transport write from a worker thread while the
    long-lived writer-lease is held on another thread of the same process.

    ``palace_path`` is a path string (resolved once, here, into an identity) or the
    :class:`PalaceIdentity` a collection was opened on. An identity is never re-resolved:
    once the lock is held it is verified, and the lock is refused with
    ``PalaceIdentityError`` if the directory is no longer the one that was opened.

    The context manager yields the :class:`PalaceIdentity` it locked and verified. A caller
    that goes on to write binds exactly that identity (``managed_write_scope`` does); it never
    stats the path again.
    """
    # The lock directory is created only after the target is captured and validated: a
    # missing target must be refused before anything exists, and creating the lock directory
    # first would create a target that is, or lies under, that directory.
    identity = _capture_lock_identity(palace_path, create=create)
    resolved = identity.path
    palace_key = lock_digest(identity.key)
    lock_dir = paths.lock_dir()
    os.makedirs(lock_dir, exist_ok=True)
    lock_path = os.path.join(lock_dir, f"mine_palace_{palace_key}.lock")

    if _held_by_this_process(palace_key):
        # This process already holds the lock for this palace — pass through.
        identity.verify(for_write=True)
        yield identity
        return

    # The stack unlocks and closes both files on every exit, including a
    # refusal of the second lock after the first was taken.
    # The lock beside the palace is keyed by path (upstream), the home lock by file
    # identity (fork). A directory this process replaced at the same path while holding
    # the side lock (``repair --mode from-sqlite --archive-existing``, ``migrate``) has a
    # new identity but the same side lock, which this process must not try to take again.
    side_lock_path = _palace_side_lock_path(resolved)
    side_key = f"side:{side_lock_path}" if side_lock_path else None
    side_held = side_key is not None and _held_by_this_process(side_key)
    with contextlib.ExitStack() as stack:
        if not side_held:
            _hold_palace_side_lock(stack, resolved, resolved)
        _hold_lock_file(stack, lock_path, resolved, 0o600)
        # Mark the hold from inside the try so it always pairs with
        # _mark_released. If it sat before the try, an async exception
        # (a SIGINT/KeyboardInterrupt) landing in the gap would orphan
        # palace_key in the holder set while the stack frees the
        # flocks, so the in-memory hold would outlive the OS locks and a later
        # re-entrant acquire would pass through and write without the flocks.
        try:
            _mark_held(palace_key)
            if side_key is not None and not side_held:
                _mark_held(side_key)
            # Hold the lock first, then refuse if the directory moved.
            identity.verify(for_write=True)
            yield identity
        finally:
            if side_key is not None and not side_held:
                _mark_released(side_key)
            _mark_released(palace_key)


class PalaceWriteLocked(MineAlreadyRunning):
    """Raised when an offline writer is refused because another writer holds the palace lock."""


@contextlib.contextmanager
def exclusive_palace_writer(palace_path, *, operation: str, create: bool = False):
    """Hold the managed palace write scope for an offline writer, or refuse.

    Offline tools (repair, dedup, compress) mutate the same Chroma database the miner
    and the MCP write tools mutate. They take the same per-palace lock through
    ``managed_write_scope`` instead of writing underneath a running writer, and they
    refuse with :class:`PalaceWriteLocked` when another writer already holds it.
    Nested use inside an already-held scope for the same palace reuses that scope.
    ``palace_path`` may be the :class:`PalaceIdentity` a collection was opened on; it is
    verified, not re-resolved, and a directory that moved is refused with
    ``PalaceIdentityError``.

    The body receives the :class:`PalaceIdentity` the lock was taken on. A body that opens
    the palace passes that identity on (``ChromaBackend.get_collection`` takes it) instead
    of deriving a new one from the path, so a directory replaced after the lock is refused.

    An offline writer works on an existing palace: a missing one is refused with
    :class:`PalaceNotFound` and nothing is created. Only ``create=True`` (an explicit first
    write into a new palace) lets the lock create the directory.
    """
    from ..write_receipts import _MANAGED_WRITE_SCOPE, managed_write_scope

    def lock_factory(target):
        # mine_palace_lock is re-entrant within a process (upstream), so a hold this
        # process took outside any managed write scope (a mine, an MCP writer lease) would
        # let the offline writer pass straight through. An offline writer is refused while
        # anyone else holds the lock, this process included; only a write scope it is
        # nested in is reused (that case never reaches the factory).
        if _MANAGED_WRITE_SCOPE.get() is None and isinstance(target, PalaceIdentity):
            if _held_by_this_process(lock_digest(target.key)):
                raise MineAlreadyRunning(f"palace {target.path} is held by this process")
            # An identity names an existing directory, so ``create`` has nothing to decide.
            return mine_palace_lock(target)
        return mine_palace_lock(target, create=create)

    stack = contextlib.ExitStack()
    try:
        scope = stack.enter_context(managed_write_scope(palace_path, lock_factory=lock_factory))
    except MineAlreadyRunning as exc:
        raise PalaceWriteLocked(
            f"{operation} refused: another writer holds the palace write lock for "
            f"{getattr(palace_path, 'path', palace_path)}. Wait for it to finish and run {operation} again."
        ) from exc
    with stack:
        yield scope.identity


#: Exit status for a command refused because another writer holds the palace lock
#: (``EX_TEMPFAIL``: try again later).
WRITE_LOCKED_EXIT_CODE = 75


@contextlib.contextmanager
def exit_75_when_write_locked():
    """Turn a :class:`PalaceWriteLocked` refusal into a one-line stderr message and exit 75.

    A :class:`PalaceNotFound` refusal (no palace to write to) exits 1 with a one-line message.
    """
    try:
        yield
    except PalaceNotFound as exc:
        print(f"  {exc}", file=sys.stderr)
        sys.exit(1)
    except PalaceWriteLocked as exc:
        print(f"  {exc}", file=sys.stderr)
        sys.exit(WRITE_LOCKED_EXIT_CODE)


def writes_under_palace_lock(operation: str, default_palace_path=None):
    """Decorate an offline writer so its live (non dry-run) calls hold the palace lock.

    ``dry_run`` is read from the call's arguments (default ``True`` when the function has
    no such parameter default). Dry runs never take the lock. ``default_palace_path`` is
    called when the caller passes no ``palace_path``.
    """
    import functools
    import inspect

    def decorate(func):
        signature = inspect.signature(func)

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            if bound.arguments.get("dry_run", True):
                return func(*args, **kwargs)
            palace_path = bound.arguments.get("palace_path")
            if not palace_path and default_palace_path is not None:
                palace_path = default_palace_path()
            with exclusive_palace_writer(palace_path, operation=operation):
                return func(*args, **kwargs)

        return wrapper

    return decorate


# Backward-compatible alias (previous patch iteration used a single global
# lock). Kept so third-party callers that imported it continue to work; new
# code should use `mine_palace_lock(palace_path)` for per-palace scoping.
mine_global_lock = mine_palace_lock
