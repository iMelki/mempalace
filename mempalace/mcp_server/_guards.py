# Loaded into mempalace.mcp_server via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.mcp_server":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.mcp_server")


def _get_result_ids(result) -> list:
    """Return ``get()`` result ids for both typed and dict-like collection results."""
    if result is None:
        return []
    ids = getattr(result, "ids", None)
    if ids is not None:
        return ids
    if isinstance(result, dict):
        return result.get("ids") or []
    getter = getattr(result, "get", None)
    if callable(getter):
        return getter("ids") or []
    return []


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="MemPalace MCP Server")
    parser.add_argument(
        "--palace",
        metavar="PATH",
        help="Path to the palace directory (overrides config file and env var)",
    )
    parser.add_argument(
        "--backend",
        metavar="NAME",
        help="Storage backend to use (default: config/env/detected/chroma)",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="Serve MCP over stdio (default) or in-process HTTP",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="HTTP host to bind when --transport=http (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="HTTP port to bind when --transport=http (default: 8765)",
    )
    parser.add_argument(
        "--tls-cert",
        metavar="PATH",
        help="PEM certificate to terminate TLS on the HTTP transport "
        "(requires --tls-key; env MEMPALACE_MCP_TLS_CERT)",
    )
    parser.add_argument(
        "--tls-key",
        metavar="PATH",
        help="PEM private key matching --tls-cert (env MEMPALACE_MCP_TLS_KEY)",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Serve a read-only tool surface: the tools that change state are hidden "
        "from tools/list and refused at dispatch (env MEMPALACE_MCP_READ_ONLY)",
    )
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        logger.debug("Ignoring unknown args: %s", unknown)
    return args


# Defaults only. Programs other than this server import this package too (the
# light server, the daemon, the hook runner, integrations), so parsing a command
# line is left to the entry points, which apply their flags with
# _apply_server_flags() before serving. A reload keeps what they applied,
# here and in _READ_ONLY and _palace_flag_given below.
_args = globals().get("_args") or _parse_args([])


def _apply_server_flags(palace=None, backend=None, read_only=False) -> None:
    """Apply ``--palace`` / ``--backend`` / ``--read-only`` to this process.

    Call it before the server handles a request: everything the import derived
    from these flags' defaults is derived again here.
    """
    global _READ_ONLY, _palace_flag_given
    global _STALE_LIBRARY_WATCHED_DISTS, _STARTUP_DIST_STATE
    global _STARTUP_DIST_VERSIONS, _STARTUP_DIST_ERRORS

    if backend:
        backend_name = str(backend).strip().lower()
        from ..backends import get_backend_class

        get_backend_class(backend_name)
        os.environ["MEMPALACE_BACKEND_EXPLICIT"] = backend_name
        os.environ["MEMPALACE_BACKEND"] = backend_name
        # The stale-library gate's watch list follows _config.backend, which
        # --backend sets through MEMPALACE_BACKEND unless config.json names a
        # backend, and its baseline was read at import for the list watched then.
        watched = _stale_library_watched_dists()
        if watched != _STALE_LIBRARY_WATCHED_DISTS:
            _STALE_LIBRARY_WATCHED_DISTS = watched
            _STARTUP_DIST_STATE = _initial_dist_state()
            _STARTUP_DIST_VERSIONS, _STARTUP_DIST_ERRORS = _STARTUP_DIST_STATE
    if palace:
        os.environ["MEMPALACE_PALACE_PATH"] = os.path.abspath(palace)
        _palace_flag_given = True
    if read_only:
        _READ_ONLY = True


_config = MempalaceConfig()

# Read-only server mode: when on, the tools in _READ_ONLY_REFUSED_TOOLS (defined
# below) are hidden from tools/list and refused at dispatch (-32003). That is a
# wider set than the _MUTATING_TOOLS the peer-writer guard uses. Resolved at
# startup: from MEMPALACE_MCP_READ_ONLY here, and from --read-only by
# _apply_server_flags().
_READ_ONLY = globals().get("_READ_ONLY", False) or env_bool("MEMPALACE_MCP_READ_ONLY", False)

_kg_by_path: dict[str, KnowledgeGraph] = {}
_kg_cache_lock = threading.Lock()

_logstream_by_path: dict[str, Logstream] = {}
_logstream_cache_lock = threading.Lock()
# CLI-compatible search temporarily redirects process-wide stderr and fd 1.
# Keep that entire scope single-threaded even when tool_search is invoked
# outside the HTTP dispatch lock (tests, embedded hosts, future transports).
_cli_search_capture_lock = threading.Lock()
# Raised by _apply_server_flags() for --palace: a palace named that way keeps
# its knowledge graph inside itself (see paths.historical_knowledge_graph_path).
_palace_flag_given: bool = globals().get("_palace_flag_given", False)

# MCP server idle auto-exit.  Stale MCP servers from ended Claude
# Code sessions do not self-terminate, accumulating ChromaDB/HNSW file
# handles on Windows.  When MEMPALACE_MCP_IDLE_HOURS is set (or defaults
# to 8 h), a background daemon thread exits the process once no request
# has been handled for that long.  Set to 0 to disable.
_MCP_IDLE_HOURS_ENV = "MEMPALACE_MCP_IDLE_HOURS"
_MCP_IDLE_HOURS_DEFAULT = 8.0
_last_request_time: float = time.monotonic()

# MCP startup/open SQLite integrity gate.
#
# The peer-writer guard prevents new concurrent writers, but an MCP server can
# still start against a palace that was already left corrupt by a prior writer
# crash/kill. Run the existing read-only SQLite quick_check once on startup/open
# and fail loudly instead of silently serving a malformed FTS5/HNSW index.
_sqlite_integrity_checked = False
_sqlite_integrity_errors: list[str] = []
_sqlite_integrity_check_error = ""
# Why no verdict exists, when none does. An empty _sqlite_integrity_errors is
# ambiguous on its own: quick_check found nothing wrong, or it never ran. Four
# exits in the refresh leave the list empty and only one of them means the
# database came back clean. This names the others — the palace with no
# chroma.sqlite3, and the palace whose database is over the startup
# probe's size limit — so the status payload can report an absence
# rather than a clean bill of health.
_sqlite_integrity_no_verdict_reason = ""
# The four fields above as one value, published by each refresh once it has
# written them, and a count of those publications. A reader that overlaps a
# refresh answers from this tuple instead of a half-written set of globals.
_sqlite_integrity_verdict = None
_sqlite_integrity_generation = 0
# Serializes quick_check runs between the async startup preflight thread and
# lazy consumers on the protocol thread (double-checked in
# _ensure_sqlite_integrity_status) so the O(database size) probe never runs
# twice concurrently.
_sqlite_integrity_refresh_lock = threading.Lock()
_SQLITE_INTEGRITY_ERROR_CODE = -32002
_SQLITE_INTEGRITY_ALLOWED_TOOLS = _tool_capabilities.SQLITE_INTEGRITY_ALLOWED_TOOLS

# The startup probe above runs PRAGMA quick_check, which reads every page of
# chroma.sqlite3 and is therefore O(database size). On multi-GB palaces it can
# exceed the MCP client's connection/handshake timeout, so the server never
# finishes starting and the client drops the connection (the peer-writer guard
# and lazy consumers all funnel through _refresh_sqlite_integrity_status). Skip
# the *startup* probe when the database exceeds this size (MB). `mempalace
# repair` still runs the full quick_check via repair.sqlite_integrity_errors
# before any destructive rebuild, so corruption is still caught where it
# matters. Set MEMPALACE_STARTUP_INTEGRITY_MAX_MB=0 to disable the gate and
# always run the startup probe.
_STARTUP_INTEGRITY_MAX_MB_ENV = "MEMPALACE_STARTUP_INTEGRITY_MAX_MB"
_STARTUP_INTEGRITY_MAX_MB_DEFAULT = 512.0


# MCP peer-writer guard.
#
# The existing per-operation palace lock serializes individual writes, but it
# cannot make another long-lived Chroma PersistentClient forget stale in-memory
# HNSW/FTS state. A mutating tool call takes the same per-palace mine lock and,
# unless the lease was already held (writable HTTP owns it for the server's
# life), call_tool releases it again when the call ends, closing the storage
# handles with it. A stdio server that wrote once and then went idle used to
# keep the lease until its process exited, so every peer session stayed
# read-only for hours. A contended call waits briefly for the holder's call
# to finish, then refuses; read tools are never gated.
_MCP_WRITER_LOCK_CM = None
_MCP_WRITER_READ_ONLY = False
_MCP_WRITER_LOCK_FAILED = False
_MCP_WRITER_LOCK_ERROR = ""
_MCP_WRITER_ATEXIT_REGISTERED = False
_MCP_ALLOW_PEER_WRITER_ENV = "MEMPALACE_MCP_ALLOW_PEER_WRITER"
# How long a mutating call waits for a peer's call to drop the lease. Peers
# hold it for one call, so this covers a write in flight; a long mine still
# refuses with -32001.
_MCP_WRITER_CALL_WAIT_SECONDS = 10.0

# Gate sets, derived in mempalace.tool_capabilities (see the flags there).
_MUTATING_TOOLS = _tool_capabilities.MUTATING_TOOLS
_PEER_WRITER_EXEMPT_TOOLS = _tool_capabilities.PEER_WRITER_EXEMPT_TOOLS
_VECTOR_WRITE_TOOLS = _tool_capabilities.VECTOR_WRITE_TOOLS
_DIVERGED_INDEX_ERROR_CODE = -32004
_READ_ONLY_REFUSED_TOOLS = _tool_capabilities.READ_ONLY_REFUSED_TOOLS


# Stale-library write gate.
#
# A long-lived MCP server imports mempalace and its storage backend once and
# then serves from those in-memory modules for the whole life of the process.
# Upgrading the package on disk mid-session (`pip install -U mempalace`,
# `uv tool upgrade`, `pipx install --force`) cannot reach it: Python caches
# modules in sys.modules and never reloads them. The server keeps accepting
# writes, produced by code the user no longer has installed, and reports
# success for every one of them.
#
# The loud variant: an upgrade can tighten mempalace's ChromaDB pin and move
# the installed ChromaDB across a
# storage-format boundary (downwards, 1.5.6 to 0.6.3), the running server kept
# serving the modules it had already loaded, and every tool call then failed
# with `no such column: collections.schema_str` until the host was restarted. In the
# quiet variant the writes succeed in
# a format the newly-installed library may not read back and nothing surfaces
# until a fresh process opens the palace. Either way nothing told the running
# server to stop first; `mempalace migrate` only recovers such a palace
# after the fact.
#
# Watched distributions are the ones whose code writes the palace on this
# machine: mempalace itself, plus chromadb when chromadb is the backend
# actually serving. Its on-disk format has moved between releases, which is
# what makes a superseded copy of it dangerous. The networked backends
# (pgvector/qdrant/milvus) keep their format server-side, so a client-library
# upgrade does not rewrite local files the same way, and they are deliberately
# left out rather than gated on a guess.
#
# chromadb is a hard dependency rather than an extra, so it is installed even
# for someone serving from pgvector, and watching it unconditionally would
# refuse that person's writes over an upgrade to a library that touches nothing
# they own. The backend is read from _config here at import, and again when
# _apply_server_flags() applies --backend. One that cannot be resolved counts as
# chroma: watching a distribution that turns out not to matter costs a restart, while
# not watching the one that does costs the silent corruption this exists to
# prevent.
#
# The resolved versions are cached behind a stat-only fingerprint, so the common
# case reads no metadata at all. That is not the same as free: building the
# fingerprint lists every search root once and stats the watched metadata files
# it finds there, and on a normal environment the listing is most of the cost.
# It is paid only by mutating tools — the refusal checks the tool name before
# anything else, so a read leaves the filesystem alone entirely. The one
# exception among reads is mempalace_status, which pays it deliberately, being
# the surface that reports this state.
#
# The cache is invalidated by that fingerprint and never by elapsed time,
# because a time window is precisely the gap a post-upgrade write slips
# through. The fingerprint covers what installers actually do: a renamed or
# removed metadata directory, and a metadata file rewritten in place. It cannot
# see a rewrite that leaves both the size and the recorded mtime untouched,
# which needs the replacement to be the same length AND to land inside the
# filesystem's timestamp granularity — nanoseconds on ext4, but roughly 15 ms
# on Windows and two seconds on FAT. An upgrade arriving minutes into a session
# clears that comfortably; an archive restore or a rewrite in the same tick as
# the previous reading does not, and that case fails open, leaving the gate no
# worse than its absence.
# -32004 belongs to the diverged-index gate; this one takes the next free code
# so a client can tell "restart the server" from "rebuild the index" without
# parsing the message.
_STALE_LIBRARY_ERROR_CODE = -32005


def _stale_library_watched_dists() -> tuple:
    """Distributions worth comparing, given the backend this server serves with."""
    watched = ["mempalace"]
    try:
        backend = str(_config.backend).strip().lower()
    except Exception:
        # Config trouble is not a reason to narrow the check.
        logger.debug("stale-library backend could not be resolved", exc_info=True)
        backend = "chroma"
    if backend == "chroma":
        watched.append("chromadb")
    return tuple(watched)


_STALE_LIBRARY_WATCHED_DISTS = _stale_library_watched_dists()
_MCP_ALLOW_STALE_LIBRARY_ENV = "MEMPALACE_MCP_ALLOW_STALE_LIBRARY"
# A distribution version is PEP 440 text. This metadata is a file on disk that
# the server does not own, and its value is quoted back to the client, so its
# shape is checked before it is echoed anywhere.
_VERSION_TEXT_RE = re.compile(r"\A[A-Za-z0-9._+!-]{1,64}\Z")
# Reported in place of a version when a distribution that was installed at
# startup is no longer installed at all. Not a valid PEP 440 version, so it can
# never collide with a real one.
_UNINSTALLED = "not installed"
_stale_library_cache_lock = threading.Lock()
_stale_library_cache: dict = {"signature": None, "versions": {}, "errors": {}}
# What has already been announced to the log, so a persistent condition is
# reported once rather than on every mutating call. These have their own lock
# because they are not part of the cached reading and outlive it: the cache is
# dropped whenever a reading fails, while what was last logged has to survive
# exactly that. Putting them behind the cache lock would also make the log
# bookkeeping contend for it on every mutating call.
_stale_library_log_lock = threading.Lock()
_stale_library_reported_errors: dict = {}
_stale_library_reported_drift: list = []


def _discard_mcp_storage_handles() -> None:
    """Close cached storage handles before changing writer-lease state.

    A stdio reader can hold a genuine read-only ``sqlite_exact`` collection
    while another process owns the palace. Once this process promotes to
    writer, that cached collection must not keep routing the mutating request
    through its ``query_only`` connection. The inverse matters for embedded
    HTTP: close writable handles before releasing the lifetime lease so no
    storage client survives beyond the ownership interval.

    Also clears per-process embedder-identity validation for this palace:
    a prior read-only open of an empty collection may have cached a "validated"
    key without recording identity on disk; promotion must re-run enforcement
    so the first writable open still labels drawers with the active model.
    """

    global \
        _client_cache, \
        _collection_cache, \
        _collection_cache_backend, \
        _collection_cache_palace, \
        _collection_open_error, \
        _palace_db_inode, \
        _palace_db_mtime, \
        _metadata_cache, \
        _metadata_cache_time

    cached_client = _client_cache
    try:
        from ..palace import clear_validated_embedder_identity, get_backend_for_palace

        backend = get_backend_for_palace(_config.palace_path)
        backend.close_palace(PalaceRef(id=_config.palace_path, local_path=_config.palace_path))
        clear_validated_embedder_identity(_config.palace_path)
    except Exception:
        logger.debug("Failed to close cached backend while changing MCP ownership", exc_info=True)
        try:
            from ..palace import clear_validated_embedder_identity

            clear_validated_embedder_identity(getattr(_config, "palace_path", None))
        except Exception:
            logger.debug(
                "Failed to clear embedder-identity cache while changing MCP ownership",
                exc_info=True,
            )

    if cached_client is not None:
        try:
            close = getattr(cached_client, "close", None)
            if callable(close):
                close()
        except Exception:
            logger.debug(
                "Failed to close MCP-local client while changing ownership",
                exc_info=True,
            )

    _client_cache = None
    _collection_cache = None
    _collection_cache_backend = None
    _collection_cache_palace = None
    _collection_open_error = None
    _palace_db_inode = 0
    _palace_db_mtime = 0.0
    _invalidate_overview_caches()


def _release_mcp_writer_lock() -> None:
    """Close writable handles and release this process's palace lease."""

    global _MCP_WRITER_LOCK_CM, _MCP_WRITER_READ_ONLY

    lock_cm = _MCP_WRITER_LOCK_CM
    if lock_cm is None:
        return

    try:
        _discard_mcp_storage_handles()
    finally:
        # Clear first so the atexit callback and embedded hosts can call this
        # repeatedly without exiting the same context manager twice.
        _MCP_WRITER_LOCK_CM = None
        _MCP_WRITER_READ_ONLY = False
        lock_cm.__exit__(None, None, None)


def _end_call_writer_lease(held_before: bool) -> None:
    """Release a lease the finished tool call took; keep one held before it.

    A release failure is logged, not raised: the call's own result (often a
    completed write) must still reach the client.
    """
    if held_before:
        return
    try:
        _release_mcp_writer_lock()
    except Exception:
        logger.exception("Failed to release the MCP writer lease after a tool call")


def _acquire_mcp_writer_lock() -> tuple[bool, str]:
    """Acquire this process's per-palace MCP writer lease.

    Returns (True, "") when this process may write. Returns (False, reason)
    when another writer owns the lease or writer initialization fails.

    Self-healing: a server that came up read-only (a peer held the lease at
    startup) RE-ATTEMPTS the non-blocking flock on every subsequent call.
    ``_mcp_peer_writer_refusal`` invokes this on each mutating tool, so once
    the holder's call ends (``call_tool`` releases a per-call lease) or the
    holder exits (the OS releases its flock on process death), the next
    mutating call transparently promotes this server to writer, with
    no restart. The flock is arbitrated by the kernel (LOCK_NB), so two servers
    can never both win the retry. ``_MCP_WRITER_READ_ONLY`` and
    ``_MCP_WRITER_LOCK_FAILED`` are now only status flags for the last attempt;
    neither short-circuits a later retry. Peer ownership and transient setup
    failures can both be corrected without restarting the MCP host.
    """

    global _MCP_WRITER_LOCK_CM, _MCP_WRITER_READ_ONLY, _MCP_WRITER_LOCK_FAILED
    global _MCP_WRITER_LOCK_ERROR, _MCP_WRITER_ATEXIT_REGISTERED

    if _MCP_WRITER_LOCK_CM is not None:
        return True, ""

    # Deliberately no sticky failure short-circuit here. A peer can exit, a
    # backend mismatch can be corrected, and lock-directory permissions can be
    # repaired while this long-lived stdio host remains alive. Each mutating
    # request therefore gets a fresh ownership attempt.

    _MCP_WRITER_READ_ONLY = False
    _MCP_WRITER_LOCK_FAILED = False
    _MCP_WRITER_LOCK_ERROR = ""

    try:
        from ..palace import (
            MineAlreadyRunning,
            backend_requires_single_writer,
            mine_palace_lock,
            resolve_backend_name,
        )

        backend_name = resolve_backend_name(_config.palace_path)
        if env_bool(_MCP_ALLOW_PEER_WRITER_ENV, False):
            if not backend_requires_single_writer(backend_name):
                return True, ""
            logger.warning(
                "%s cannot bypass the single-writer requirement for local backend %r",
                _MCP_ALLOW_PEER_WRITER_ENV,
                backend_name,
            )

        lock_cm = mine_palace_lock(_config.palace_path)
        lock_cm.__enter__()
    except MineAlreadyRunning as exc:
        _MCP_WRITER_READ_ONLY = True
        _MCP_WRITER_LOCK_ERROR = (
            "another mempalace writer already holds the palace lock for "
            f"{_config.palace_path!r}: {exc}"
        )
        return False, _MCP_WRITER_LOCK_ERROR
    except Exception as exc:
        _MCP_WRITER_LOCK_FAILED = True
        _MCP_WRITER_LOCK_ERROR = (
            "could not acquire MCP peer-writer lock for "
            f"{_config.palace_path!r}: {exc!r}; refusing this mutating tool "
            "because peer-writer protection could not be established; a later "
            "mutating request will retry ownership"
        )
        logger.error(_MCP_WRITER_LOCK_ERROR)
        return False, _MCP_WRITER_LOCK_ERROR

    # The flock is held from __enter__ onward. Anything that fails while we
    # finish promotion must release it in this try/finally — otherwise the
    # open lock-file handle pins mine_palace_*.lock until process death
    # (Windows: "being used by another process") when a tool takes the lease
    # and then wedges mid-setup.
    try:
        _MCP_WRITER_LOCK_CM = lock_cm
        import atexit

        if not _MCP_WRITER_ATEXIT_REGISTERED:
            atexit.register(_release_mcp_writer_lock)
            _MCP_WRITER_ATEXIT_REGISTERED = True
        # Reads performed before promotion may have cached a query-only SQLite
        # collection. Drop it while ownership is held so the pending mutating
        # request reopens a writable handle rather than failing on query_only.
        _discard_mcp_storage_handles()
        _MCP_WRITER_READ_ONLY = False
        _MCP_WRITER_LOCK_FAILED = False
        _MCP_WRITER_LOCK_ERROR = ""
        return True, ""
    except Exception as exc:
        _MCP_WRITER_LOCK_CM = None
        _MCP_WRITER_READ_ONLY = False
        try:
            lock_cm.__exit__(None, None, None)
        except Exception:
            logger.debug(
                "Failed to release palace lock after aborted writer setup",
                exc_info=True,
            )
        _MCP_WRITER_LOCK_FAILED = True
        _MCP_WRITER_LOCK_ERROR = (
            "could not acquire MCP peer-writer lock for "
            f"{_config.palace_path!r}: {exc!r}; refusing this mutating tool "
            "because peer-writer protection could not be established; a later "
            "mutating request will retry ownership"
        )
        logger.error(_MCP_WRITER_LOCK_ERROR)
        return False, _MCP_WRITER_LOCK_ERROR


def _mcp_peer_writer_refusal(req_id, tool_name: str):
    if tool_name not in _MUTATING_TOOLS or tool_name in _PEER_WRITER_EXEMPT_TOOLS:
        return None

    ok, reason = _acquire_mcp_writer_lock()
    # Only contention waits; a setup failure would not fix itself in time.
    deadline = time.monotonic() + _MCP_WRITER_CALL_WAIT_SECONDS
    while not ok and _MCP_WRITER_READ_ONLY and time.monotonic() < deadline:
        time.sleep(0.1)
        ok, reason = _acquire_mcp_writer_lock()
    if ok:
        return None

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {
            "code": -32001,
            "message": (
                "MCP writer initialization failed; this server is read-only for mutating tools"
                if _MCP_WRITER_LOCK_FAILED
                else "Peer MCP writer active; this server is read-only for mutating tools"
            ),
            "data": {
                "tool": tool_name,
                "palace": _config.palace_path,
                "reason": reason,
                "failure_kind": (
                    "initialization_failed" if _MCP_WRITER_LOCK_FAILED else "peer_contention"
                ),
            },
        },
    }


def _startup_integrity_size_limit_bytes() -> int:
    """Byte size above which the startup SQLite quick_check is skipped.

    Returns 0 when the gate is disabled (``MEMPALACE_STARTUP_INTEGRITY_MAX_MB``
    set to 0 or a negative number), meaning the startup probe always runs. An
    unparseable value means the default.
    """
    mb = env_float(_STARTUP_INTEGRITY_MAX_MB_ENV, _STARTUP_INTEGRITY_MAX_MB_DEFAULT)
    if mb <= 0:
        return 0
    return int(mb * 1024 * 1024)


def _rendered_mb(*byte_counts: float) -> tuple[str, ...]:
    """Render byte counts as MB strings that stay distinguishable from each other.

    Whole megabytes turned a 1.4 MB database against a 1 MB limit into "is 1 MB,
    over the 1 MB limit", and a sub-megabyte limit into "0 MB, over the 0 MB
    limit" — a sentence that reads as a contradiction and hides the very
    comparison it is reporting. The limit is read from the environment as a
    float, so neither end is guaranteed to be a round number. Widening the
    precision until the rendered values differ keeps the common case ("1954 MB,
    over the 512 MB limit") free of noise digits.
    """
    values = [count / (1024 * 1024) for count in byte_counts]
    for digits in range(4):
        rendered = tuple(f"{value:.{digits}f}" for value in values)
        # Distinct is not enough on its own: 0.6 MB over a 0.5 MB limit renders
        # as "1" over "0" at zero digits, which is distinct and wrong in both
        # numbers. A value that survives rounding to nothing has been rounded
        # past the point of describing itself.
        if len(set(rendered)) == len(rendered) and not any(
            float(text) == 0 and value > 0 for text, value in zip(rendered, values)
        ):
            return rendered
    return tuple(f"{value:.3f}" for value in values)


def _refresh_sqlite_integrity_status() -> None:
    """Refresh the MCP startup SQLite/FTS5 integrity gate.

    Uses repair.sqlite_integrity_status(), which wraps the read-only
    quick_check backing repair preflight and adds whether a verdict exists at
    all. A failure here is treated as an integrity failure so the server does
    not proceed silently after a malformed FTS5 index or other SQLite-layer
    corruption.
    """

    with _sqlite_integrity_refresh_lock:
        _refresh_sqlite_integrity_status_locked()


def _refresh_sqlite_integrity_status_locked() -> None:
    # Probe body; callers must hold _sqlite_integrity_refresh_lock.
    global _sqlite_integrity_checked
    global _sqlite_integrity_errors
    global _sqlite_integrity_check_error
    global _sqlite_integrity_no_verdict_reason

    # Deliberately not cleared up front. _sqlite_integrity_payload reads these
    # globals without the lock, and _ensure_sqlite_integrity_status short-
    # circuits on _sqlite_integrity_checked, which a previous skip already set
    # to True. Clearing here and re-populating after os.path.getsize would open
    # a window in which a reader sees checked=True, errors=[] and no reason —
    # the clean verdict nobody produced that this whole path exists to prevent.
    # Each exit below sets it instead, and the order within an exit is chosen
    # so every window falls on the safe side. Entering the skip records the
    # reason before the other three, so a reader cannot catch an empty error
    # list that nothing explains. Leaving it clears the reason only once the
    # fresh errors are in place, so the reader catching that half sees a stale
    # "no verdict" rather than a clean one it was never entitled to.
    if not _config.palace_path or not _is_chroma_backend():
        _sqlite_integrity_checked = True
        _sqlite_integrity_errors = []
        _sqlite_integrity_check_error = ""
        _sqlite_integrity_no_verdict_reason = ""
        _publish_sqlite_integrity_verdict()
        return

    max_bytes = _startup_integrity_size_limit_bytes()
    if max_bytes > 0:
        sqlite_path = os.path.join(_config.palace_path, "chroma.sqlite3")
        try:
            db_bytes = os.path.getsize(sqlite_path)
        except OSError:
            db_bytes = 0
        if db_bytes > max_bytes:
            # Reason first: it is the field that distinguishes this state from a
            # clean verdict, so a lock-free reader must never catch the other
            # three updated while it still says nothing was skipped. Writing
            # this exit's own reason also keeps it from inheriting the previous
            # probe's: a palace that had no database when the server started,
            # and has an oversized one now, must not still be described as
            # having no database at all.
            db_mb, limit_mb = _rendered_mb(db_bytes, max_bytes)
            _sqlite_integrity_no_verdict_reason = (
                f"startup integrity check skipped: {sqlite_path} is "
                f"{db_mb} MB, over the {limit_mb} MB limit "
                f"({_STARTUP_INTEGRITY_MAX_MB_ENV}); no quick_check has run "
                "against this palace. Run `mempalace repair` for a full check."
            )
            _sqlite_integrity_checked = True
            _sqlite_integrity_errors = []
            _sqlite_integrity_check_error = ""
            _publish_sqlite_integrity_verdict()
            logger.warning(
                "SQLite startup integrity check skipped: %s is %s MB "
                "(> %s MB limit); PRAGMA quick_check would block MCP "
                "startup. Run `mempalace repair` for a full check, or set "
                "%s (MB; 0 disables the limit).",
                sqlite_path,
                db_mb,
                limit_mb,
                _STARTUP_INTEGRITY_MAX_MB_ENV,
            )
            return

    try:
        from ..repair import sqlite_integrity_status

        status = sqlite_integrity_status(_config.palace_path)
    except Exception as exc:
        _sqlite_integrity_check_error = (
            f"sqlite integrity probe failed: {type(exc).__name__}: {exc}"
        )
        _sqlite_integrity_errors = [_sqlite_integrity_check_error]
        _sqlite_integrity_no_verdict_reason = ""
    else:
        fresh_errors = [str(error) for error in status.errors if str(error)]
        # Entering "no verdict" records the reason before the list it explains,
        # and leaving it clears the reason only once the fresh errors are in
        # place. The payload reads the published tuple, not these globals one
        # by one; the order still keeps a lock-free reader of the globals on
        # the safer side of each branch.
        if status.checked:
            _sqlite_integrity_errors = fresh_errors
            _sqlite_integrity_no_verdict_reason = ""
        else:
            _sqlite_integrity_no_verdict_reason = status.reason
            _sqlite_integrity_errors = fresh_errors
        _sqlite_integrity_check_error = ""

    _sqlite_integrity_checked = True
    _publish_sqlite_integrity_verdict()

    if _sqlite_integrity_errors:
        logger.error(
            "SQLite integrity check failed for palace=%s (SQLite %s): %s",
            _config.palace_path,
            sqlite3.sqlite_version,
            "; ".join(_sqlite_integrity_errors[:3]),
        )


def _ensure_sqlite_integrity_status() -> None:
    if _sqlite_integrity_checked:
        return
    with _sqlite_integrity_refresh_lock:
        # Double-checked: the startup preflight thread may have finished the
        # probe while this caller waited on the lock — don't pay the
        # O(database size) quick_check twice.
        if not _sqlite_integrity_checked:
            _refresh_sqlite_integrity_status_locked()


def _publish_sqlite_integrity_verdict() -> None:
    # Callers hold _sqlite_integrity_refresh_lock and have written every field.
    global _sqlite_integrity_verdict, _sqlite_integrity_generation
    _sqlite_integrity_verdict = (
        _sqlite_integrity_checked,
        _sqlite_integrity_errors,
        _sqlite_integrity_check_error,
        _sqlite_integrity_no_verdict_reason,
    )
    _sqlite_integrity_generation += 1


def _sqlite_integrity_view():
    """One whole verdict: the globals, or the published tuple during a refresh.

    The globals are read once each. If a refresh was writing them meanwhile,
    it either still holds the refresh lock or has published since, and the
    published tuple is the last verdict it wrote in full.
    """
    generation = _sqlite_integrity_generation
    checked = _sqlite_integrity_checked
    errors = _sqlite_integrity_errors
    check_error = _sqlite_integrity_check_error
    reason = _sqlite_integrity_no_verdict_reason
    verdict = _sqlite_integrity_verdict
    if verdict is not None and (
        _sqlite_integrity_refresh_lock.locked() or generation != _sqlite_integrity_generation
    ):
        checked, errors, check_error, reason = _sqlite_integrity_verdict
    if not isinstance(errors, (list, tuple)):
        errors = ()
    else:
        errors = tuple(errors)
    return checked, errors, check_error or "", reason or ""


def _sqlite_integrity_payload() -> dict:
    _ensure_sqlite_integrity_status()
    checked, errors, check_error, reason = _sqlite_integrity_view()

    # The integrity gate only knows how to check chroma.sqlite3, and
    # _refresh_sqlite_integrity_status short-circuits for non-chroma backends,
    # so on a non-chroma backend no quick_check runs. Reporting checked/ok true
    # would imply a verification that never happened and reference a
    # chroma.sqlite3 the active backend does not use. Recorded errors
    # only ever come from the chroma path, so surface them regardless of the
    # backend lookup (which may itself fail); only the clean case is
    # reclassified as not-applicable. ``errors`` is the generation captured
    # above: the backend lookup must not observe a later refresh.
    if not errors:
        try:
            backend_name = _selected_backend_name()
        except Exception:
            logger.debug("backend resolution failed for integrity payload", exc_info=True)
            backend_name = ""
        if backend_name != "chroma":
            return {
                "checked": False,
                "ok": None,
                # A property of this process, not of the backend, and every
                # payload shape is deliberately kept parallel on it.
                "sqlite_version": sqlite3.sqlite_version,
                "palace": _config.palace_path or "",
                "sqlite_path": "",
                "error_count": 0,
                "errors": [],
                "reason": (
                    "chroma.sqlite3 integrity check does not run for backend "
                    f"{backend_name or 'unknown'!r}"
                ),
            }

        # Same rule, and the refresh records a reason for each way of reaching
        # it: the startup probe skipped above a size limit, and a chroma palace
        # with no database to open. Reporting checked/ok true for either says a
        # build examined the database and found it clean when none ever opened
        # it. A palace whose file is unreachable rather than absent does not
        # arrive here at all: its probe recorded an error, so it falls through
        # to the verdict payload below with `ok: false`.
        #
        # Asked after the backend and not before it: both reasons describe a
        # chroma path, so a server running something else has to be told that
        # rather than handed a reason about a chroma.sqlite3 it never uses.
        if reason:
            return {
                "checked": False,
                "ok": None,
                "sqlite_version": sqlite3.sqlite_version,
                "palace": _config.palace_path or "",
                "sqlite_path": os.path.join(_config.palace_path, "chroma.sqlite3")
                if _config.palace_path
                else "",
                "error_count": 0,
                "errors": [],
                "reason": reason,
            }

    payload = {
        "checked": checked,
        "ok": not errors,
        # Which SQLite produced this verdict. An "ok" from a build that cannot
        # detect a given FTS5 fault is not the same claim as an "ok" from one
        # that can, and the two are otherwise indistinguishable here.
        "sqlite_version": sqlite3.sqlite_version,
        "palace": _config.palace_path,
        "sqlite_path": os.path.join(_config.palace_path, "chroma.sqlite3")
        if _config.palace_path
        else "",
        "error_count": len(errors),
        "errors": list(errors[:10]),
    }

    if len(errors) > 10:
        payload["truncated"] = len(errors) - 10

    if check_error:
        payload["check_error"] = check_error

    return payload


def _mcp_sqlite_integrity_refusal(req_id, tool_name: str):
    if tool_name in _SQLITE_INTEGRITY_ALLOWED_TOOLS:
        return None

    _ensure_sqlite_integrity_status()
    errors = _sqlite_integrity_view()[1]

    if not errors:
        return None

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {
            "code": _SQLITE_INTEGRITY_ERROR_CODE,
            "message": (
                "Palace SQLite integrity check failed; refusing tool call "
                "until the palace is repaired"
            ),
            "data": {
                "tool": tool_name,
                "palace": _config.palace_path or "",
                "sqlite_path": (
                    os.path.join(_config.palace_path, "chroma.sqlite3")
                    if _config.palace_path
                    else ""
                ),
                "errors": list(errors[:10]),
                "error_count": len(errors),
                # This is the payload an operator is most likely to paste into
                # a report, so it carries the build behind the verdict too.
                "sqlite_version": sqlite3.sqlite_version,
                "hint": (
                    "Stop all MemPalace MCP clients/writers, back up the palace, "
                    "repair the SQLite/FTS5 corruption offline, then run "
                    "mempalace_reconnect or restart the MCP server."
                ),
            },
        },
    }


def _mcp_idle_timeout_secs() -> float:
    """Return the configured MCP idle timeout in seconds (0 = disabled).

    An unparseable value disables the timeout rather than meaning the default.
    """
    if env_str(_MCP_IDLE_HOURS_ENV) is None:
        return _MCP_IDLE_HOURS_DEFAULT * 3600
    return max(0.0, env_float(_MCP_IDLE_HOURS_ENV, 0.0)) * 3600


def _resolve_kg_path() -> str:
    return paths.knowledge_graph_path(_config.palace_path, explicit=_palace_flag_given)


def _with_kg_notice(payload):
    """Add the palace's knowledge-graph notice, if any, to a KG tool response.

    The notice is also logged, once per process.
    """
    notice = knowledge_graph_notice(_config.palace_path, explicit=_palace_flag_given)
    if notice:
        if first_time("kg-notice", notice):
            logger.warning(notice)
        if isinstance(payload, dict):
            payload["notice"] = notice
    return payload


def _canonicalize_kg_path(path: str) -> str:
    """Canonicalize a KG cache key so aliases collapse onto one entry.

    ``realpath`` resolves symlinks: two tenants pointing at the same
    SQLite file via different layouts (``/srv/A`` and
    ``/srv/link-to-A``) hit a single cached ``KnowledgeGraph`` rather
    than opening duplicate connections. ``normcase`` normalizes Windows
    drive-letter casing (``C:\\palace`` vs ``c:\\palace``) and
    path-separator style; on POSIX it returns the input unchanged.
    """
    return os.path.normcase(os.path.realpath(path))


def _get_kg(canonical_path=None, read=False) -> KnowledgeGraph:
    """Return the cached ``KnowledgeGraph`` for the resolved palace.

    When ``canonical_path`` is ``None`` (default), the path is resolved
    from module state and canonicalized. Callers like :func:`_call_kg`
    that have already captured a canonical key before entering a retry
    loop should pass it through here so the dict insertion uses the same
    key the caller will later use for eviction. Recomputing the key
    inside this function would let ``MEMPALACE_PALACE_PATH`` rotation,
    a symlink remap, or a mount remap between the captured value and
    this call drift the insert and evict keys apart, stranding a closed
    handle under one key while the lookup probes another.

    With ``read``, a palace with no graph file gets an empty, uncached
    in-memory graph: a read never creates the file.
    """
    path = (
        canonical_path if canonical_path is not None else _canonicalize_kg_path(_resolve_kg_path())
    )
    kg = _kg_by_path.get(path)
    if kg is not None:
        return kg
    if read and not os.path.isfile(path):
        return KnowledgeGraph.empty()
    with _kg_cache_lock:
        kg = _kg_by_path.get(path)
        if kg is None:
            kg = KnowledgeGraph(db_path=path)
            _kg_by_path[path] = kg
    return kg


def _call_kg(op, read=False):
    """Run ``op(kg)`` against the cached KG with one-shot retry on close.

    Race we're guarding against: a handler grabs ``kg = _get_kg()`` and is
    about to call ``kg.add_triple(...)`` when ``tool_reconnect`` fires on
    another thread, drains ``_kg_by_path``, and closes the underlying
    sqlite3.Connection. The handler's call then raises
    ``sqlite3.ProgrammingError: Cannot operate on a closed database`` and
    bubbles up as a -32000 to the MCP client even though the user just
    asked for a reconnect.

    Catch that single class of error, evict the stale entry from the
    cache (only if it still points at the closed instance — another
    thread may have already replaced it), and try once more with a fresh
    KG. Beyond one retry give up: a second close means we're losing a
    sustained race we won't win in this loop, and a hung loop is worse
    than a clear failure surface.

    The canonical path is captured once at the top and threaded through
    every ``_get_kg`` call plus the eviction lookup. Doing canonicalize
    only here means an ``OSError`` from ``realpath`` (transient Windows
    junction loss, broken mount) surfaces cleanly before any handler
    runs instead of masking a ``sqlite3.ProgrammingError`` mid-retry.
    Passing the captured key through to ``_get_kg`` also locks the
    insert key to the evict key even if FS or env state mutates between
    attempts, preventing a closed handle from leaking under a stale
    key the lookup no longer matches.

    ``read`` ops on a palace with no graph file run against an empty graph
    (see :func:`_get_kg`).
    """
    path = _canonicalize_kg_path(_resolve_kg_path())
    for attempt in range(2):
        kg = _get_kg(path, read=True) if read else _get_kg(path)
        try:
            return op(kg)
        except sqlite3.ProgrammingError:
            if attempt == 0:
                with _kg_cache_lock:
                    if _kg_by_path.get(path) is kg:
                        _kg_by_path.pop(path, None)
                continue
            raise


def _resolve_logstream_path() -> str:
    """Resolve the RFC 003 logstream database path in the active palace.

    Fails clearly (ValueError) when no palace path is configured — the
    logstream must never silently write outside the palace directory.
    """
    palace_path = getattr(_config, "palace_path", None) or MempalaceConfig().palace_path
    if not palace_path:
        raise ValueError("no palace path configured; run mempalace init first")
    return os.path.join(os.path.expanduser(palace_path), LOGSTREAM_DB_FILENAME)


def _get_logstream(canonical_path=None) -> Logstream:
    """Return the cached ``Logstream`` for the resolved palace.

    Same canonical-key contract as :func:`_get_kg`: callers inside a retry
    loop pass the captured key through so insert and evict keys cannot
    drift apart under palace-path rotation.
    """
    path = (
        canonical_path
        if canonical_path is not None
        else _canonicalize_kg_path(_resolve_logstream_path())
    )
    ls = _logstream_by_path.get(path)
    if ls is not None:
        return ls
    with _logstream_cache_lock:
        ls = _logstream_by_path.get(path)
        if ls is None:
            ls = Logstream(db_path=path)
            _logstream_by_path[path] = ls
    return ls


def _call_logstream(op):
    """Run ``op(logstream)`` with one-shot retry on a closed connection.

    Mirrors :func:`_call_kg`: ``tool_reconnect`` on another thread can
    close the cached handle between lookup and use; evict the stale entry
    and retry once with a fresh instance.
    """
    path = _canonicalize_kg_path(_resolve_logstream_path())
    for attempt in range(2):
        ls = _get_logstream(path)
        try:
            return op(ls)
        except sqlite3.ProgrammingError:
            if attempt == 0:
                with _logstream_cache_lock:
                    if _logstream_by_path.get(path) is ls:
                        _logstream_by_path.pop(path, None)
                continue
            raise


_client_cache = None
_collection_cache = None
_collection_cache_backend = None
_collection_cache_palace = None
_collection_open_error = None
_palace_db_inode = 0  # inode of chroma.sqlite3 at cache time
_palace_db_mtime = 0.0  # mtime of chroma.sqlite3 at cache time
# System generation the session client was opened on. -1 until the first open.
_client_system_generation = -1


def _is_transient_index_error(result) -> bool:
    # Chroma can return "Internal error: Error finding id" during the
    # HNSW flush window after a bulk CLI mine — SQLite rows are
    # committed but the binary segment metadata isn't flushed yet.
    # Self-heals once the flush completes (~30-60s).
    if not isinstance(result, dict):
        return False
    err = result.get("error", "")
    if not isinstance(err, str):
        return False
    err_l = err.lower()
    return (
        "error finding id" in err_l
        or "internal error" in err_l
        or "stale-index" in err_l
        or "stale index" in err_l
    )


def _force_chroma_cache_reset() -> None:
    # Drop both the MCP-local client cache and the shared backend's
    # per-palace cache so the next call rebuilds against the post-flush
    # state. Without clearing _DEFAULT_BACKEND._clients the retry
    # would just hit the same stale handle, since tool_search routes
    # via search_memories -> palace.get_collection -> backend cache.
    global \
        _client_cache, \
        _collection_cache, \
        _collection_cache_backend, \
        _collection_cache_palace, \
        _collection_open_error, \
        _palace_db_inode, \
        _palace_db_mtime, \
        _metadata_cache, \
        _metadata_cache_time
    cached_client = _client_cache
    _client_cache = None
    _collection_cache = None
    _collection_cache_backend = None
    _collection_cache_palace = None
    _collection_open_error = None
    _palace_db_inode = 0
    _palace_db_mtime = 0.0
    _invalidate_overview_caches()
    # This runs on the transient-index-error retry path, which drops caches to
    # re-observe the palace after a transient index error. The capacity verdict
    # is another cached view of that same palace, so it must be dropped too, or
    # the retry could be answered from the pre-error verdict (its 10 s ceiling
    # outlasts the 2 s retry sleep).
    reset_hnsw_capacity_cache()
    try:
        from ..palace import get_backend_for_palace

        backend = get_backend_for_palace(_config.palace_path)
        backend.close_palace(PalaceRef(id=_config.palace_path, local_path=_config.palace_path))
    except Exception:
        logger.debug("Failed to close cached Chroma backend during cache reset", exc_info=True)
    if cached_client is not None:
        try:
            close = getattr(cached_client, "close", None)
            if callable(close):
                close()
        except Exception:
            logger.debug(
                "Failed to close MCP-local Chroma client during cache reset", exc_info=True
            )
    # Hook closes any session client this reset did not already drop, and the
    # generation advances so the reopen is not treated as the same System.
    if not _clear_chroma_system_cache():
        logger.debug("Failed to clear Chroma shared system cache during cache reset")


# ── Vector-search disabled flag ──────────────────────────────────
# Set when ``hnsw_capacity_status`` reports a divergence between sqlite
# and the HNSW segment large enough that chromadb would segfault on
# segment load. While this is set, vector-shaped tools (``search``,
# ``check_duplicate``) route to the sqlite-only BM25 fallback in
# :func:`mempalace.searcher._bm25_only_via_sqlite`. Cleared after a
# successful repair via :func:`tool_reconnect` (which re-runs the probe).
_vector_disabled = False
_vector_disabled_reason = ""
# Machine-readable companion to ``_vector_disabled_reason`` (#51). The
# reason is free prose from the probe; the code is a small closed set so a
# caller can tell "the probe timed out" apart from "the probe found real
# divergence" without substring-matching a sentence.
_vector_disabled_code = ""
# Transition bookkeeping (#51). The flap was only visible by counting log
# lines by hand (8 disable + 8 re-enable in one ~3h bridge lifetime);
# these make it self-reporting and give the fallback block a ``since``.
_vector_state_changed_at = datetime.now().astimezone().isoformat()
_vector_state_changed_monotonic = time.monotonic()
_vector_state_transitions = 0
# Optional[dict] (not ``dict | None``) keeps Python 3.9 import-time
# parsing happy — PEP 604 unions in annotations only became unconditional
# at module-eval time in 3.10.
_vector_capacity_status: Optional[dict] = None

# ── HNSW capacity probe budgets (#51) ────────────────────────────────────
# All three of these used to be 5.0s. That is the bug. The probe itself was
# MEASURED at 4.1–5.4s against the live 1 030 543-drawer palace (three
# consecutive read-only runs: 5.367 / 4.129 / 4.157s), and a per-step
# breakdown under host contention peaked at 12.495s. A probe that straddles
# its own lease loses its own race, and evidence discarded 5s after it was
# proven forces an immediate re-roll of the same dice — measured at 8
# "vector search is disabled" + 8 "vector search re-enabled" transitions in
# a single ~3h bridge lifetime.
#
# Soft TTL: proven-healthy evidence is served without blocking until it is
# this old; past it a refresh probe starts. 300s is the DOUBLE-FAULT
# budget, because the cache key is already content-addressed over
# chroma.sqlite3 and index_metadata.pickle (see _hnsw_capacity_probe_key),
# so any write already forces a miss and the TTL only matters when that
# detection ALSO fails. 300s × the measured peak ingest of 66.7
# embeddings/s = 20 000 unobserved embeddings = 19.4% of this palace's
# measured 103 054 divergence tolerance, i.e. under half of one 50 000
# sync_threshold flush window.
_HNSW_CAPACITY_CACHE_TTL_SECONDS = 300.0
# Hard ceiling: past this, proven evidence is discarded and we fail closed
# even while a probe is still trying. 900s × 66.7/s = 60 000 = 58% of the
# 103 054 tolerance and 1.2 flush windows, still inside the measured
# 19.5-minute arithmetic cliff (77 916 headroom ÷ 66.7/s) with no margin
# left over. Do not raise it without re-measuring peak ingest.
_HNSW_CAPACITY_EVIDENCE_MAX_AGE_SECONDS = 900.0
# How long a caller with no usable evidence blocks. Must stay well under
# the probe lease: when the waiter and the lease are equal, a slow probe is
# torn down and restarted forever instead of surviving to populate the
# cache for the next caller. 15.0 ≈ 3× the measured 5.12s worst case for
# the fast probe path.
_HNSW_CAPACITY_WAITER_TIMEOUT_SECONDS = 15.0
# The probe's flight lease. 30.0 ≈ 6× the measured 5.12s p100 of the fast
# probe path and still clears the 12.495s worst case observed under host
# contention, so a healthy probe never expires mid-flight.
_HNSW_CAPACITY_PROBE_TIMEOUT_SECONDS = 30.0

_hnsw_capacity_condition = threading.Condition()
_hnsw_capacity_cache: dict = {}
_hnsw_capacity_inflight: dict = {}
_hnsw_capacity_generation = 0
# Last probe result that PROVED capacity healthy, as
# (monotonic_at, status, probe_key). Kept so a slow or wedged probe degrades
# to BOUNDED STALENESS instead of flipping vector search off (#51).
#
# It is only ever honoured for its OWN probe key. That key is
# content-addressed over chroma.sqlite3 and index_metadata.pickle, so a key
# match means the palace bytes have not moved since the evidence was
# gathered — the evidence is still literally true, merely old. A key change
# means the palace really did change and we fail closed as before. The
# record is cleared by _invalidate_hnsw_capacity_probe_cache() and by any
# probe that read the palace and could not prove health, so a live negative
# always outranks stale positive evidence — that is the divergence guard.
_hnsw_capacity_proven: Optional[tuple] = None

# status -> machine-readable disable code for results produced by
# hnsw_capacity_status() itself. Probe-machinery failures carry their own
# code via _probe_unavailable_status().
_HNSW_STATUS_REASON_CODES = {
    "diverged": "divergence_confirmed",
    "unknown": "palace_state_unreadable",
}


def _file_cache_identity(path: str) -> tuple:
    try:
        stat = os.stat(path)
        return (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (None, None, None, None)


def _hnsw_capacity_probe_key(palace_path: str, collection_name: str) -> tuple:
    db_path = os.path.join(palace_path, "chroma.sqlite3")
    try:
        segment_id = _vector_segment_id(palace_path, collection_name)
    except Exception:
        segment_id = None
    metadata_path = (
        os.path.join(palace_path, segment_id, "index_metadata.pickle")
        if segment_id is not None
        else ""
    )
    return (
        os.path.normcase(os.path.realpath(palace_path)),
        collection_name,
        *_file_cache_identity(db_path),
        segment_id,
        *_file_cache_identity(metadata_path),
        _hnsw_capacity_generation,
    )


def _probe_unavailable_status(message: str, reason_code: str = "probe_unavailable") -> dict:
    return {
        "segment_id": None,
        "sqlite_count": None,
        "hnsw_count": None,
        "divergence": None,
        "diverged": True,
        "status": "probe-unavailable",
        "reason_code": reason_code,
        "message": message,
    }


def _capacity_is_proven_healthy(info: dict) -> bool:
    """True only when the probe positively proved capacity is within tolerance."""
    return info.get("status") == "ok" and info.get("diverged") is False


def _hnsw_reason_code(info: dict) -> str:
    """Machine-readable disable code for a non-healthy capacity result."""
    code = info.get("reason_code")
    if code:
        return str(code)
    return _HNSW_STATUS_REASON_CODES.get(info.get("status"), "capacity_not_proven")


def _proven_evidence_within(max_age: float, key: tuple) -> Optional[dict]:
    """Return the last proven-healthy status for ``key`` if young enough.

    Requires an exact probe-key match: stale evidence is only served while
    the palace bytes it describes are unchanged. Caller must hold
    ``_hnsw_capacity_condition``. The returned copy is annotated so a
    consumer can see it is not a fresh reading.
    """
    if _hnsw_capacity_proven is None:
        return None
    proven_at, status, proven_key = _hnsw_capacity_proven
    if proven_key != key:
        return None
    age = time.monotonic() - proven_at
    if age > max_age:
        return None
    out = dict(status)
    out["evidence_stale"] = True
    out["evidence_age_seconds"] = round(age, 3)
    return out


def _degrade_or_fail_closed(reason_code: str, message: str, key: tuple) -> dict:
    """Serve bounded-stale proven evidence for ``key``, else fail closed.

    A probe that is merely slow, wedged, or could not be started is *not*
    evidence of divergence, so tearing vector search down for it converts a
    latency problem into a correctness downgrade across a million drawers
    (#51). When the palace bytes are unchanged (exact probe-key match) and
    the last proof is younger than
    ``_HNSW_CAPACITY_EVIDENCE_MAX_AGE_SECONDS``, that proof still describes
    the current state and is honoured. Past the ceiling, or for any changed
    palace, we fail closed exactly as before.

    Caller must hold ``_hnsw_capacity_condition``.
    """
    stale = _proven_evidence_within(_HNSW_CAPACITY_EVIDENCE_MAX_AGE_SECONDS, key)
    if stale is not None:
        stale["evidence_degraded_by"] = reason_code
        return stale
    return _probe_unavailable_status(message, reason_code)


def _run_hnsw_capacity_probe(
    key: tuple,
    flight_key: tuple,
    token: object,
    palace_path: str,
    collection_name: str,
) -> None:
    try:
        info = hnsw_capacity_status(palace_path, collection_name)
        if not isinstance(info, dict):
            raise TypeError("HNSW capacity probe returned a non-object result")
        resolved = dict(info)
    except Exception as exc:
        logger.debug("HNSW capacity probe raised", exc_info=True)
        resolved = _probe_unavailable_status(
            f"HNSW capacity probe failed ({type(exc).__name__}); vector search is disabled",
            "probe_raised",
        )
    global _hnsw_capacity_proven
    with _hnsw_capacity_condition:
        flight = _hnsw_capacity_inflight.get(flight_key)
        if flight is None or flight["token"] is not token or flight["key"] != key:
            return
        if _capacity_is_proven_healthy(resolved):
            _hnsw_capacity_proven = (time.monotonic(), dict(resolved), key)
        elif resolved.get("status") != "probe-unavailable":
            # The probe read the palace and could not prove health (real
            # divergence, or unreadable state). A live negative must always
            # outrank stale positive evidence — this is the divergence guard.
            _hnsw_capacity_proven = None
        _hnsw_capacity_cache[key] = (time.monotonic(), dict(resolved))
        if len(_hnsw_capacity_cache) > 8:
            oldest = min(
                _hnsw_capacity_cache,
                key=lambda item: _hnsw_capacity_cache[item][0],
            )
            if oldest != key:
                _hnsw_capacity_cache.pop(oldest, None)
        _hnsw_capacity_inflight.pop(flight_key, None)
        _hnsw_capacity_condition.notify_all()


def _cached_hnsw_capacity_status(
    palace_path: str,
    collection_name: str,
    *,
    wait_timeout: Optional[float] = None,
) -> dict:
    """Return one fresh probe per DB identity, coalescing concurrent callers.

    Every caller uses a daemon probe and a bounded lease. A stuck probe cannot
    hold the serial flight forever, and a late result from an expired flight is
    ignored instead of becoming fresh evidence.

    Evidence expiry is a soft/hard split (#51). At
    ``_HNSW_CAPACITY_CACHE_TTL_SECONDS`` a refresh probe starts, but a proof
    that is still key-exact — i.e. the palace bytes have not moved — keeps
    being honoured until ``_HNSW_CAPACITY_EVIDENCE_MAX_AGE_SECONDS``, so a
    slow probe costs latency instead of flipping vector search off. Past the
    hard ceiling, or for any palace whose bytes changed, we fail closed
    exactly as before. Before this split all three budgets were 5.0s and a
    4.1–5.4s probe raced its own lease every 5 seconds.

    ``wait_timeout=None`` resolves the module default at call time so tests
    (and operators) can retune the constant without rebinding this default.
    """
    started_at = time.monotonic()
    key = _hnsw_capacity_probe_key(palace_path, collection_name)
    flight_key = key[:2]
    resolved_wait = _HNSW_CAPACITY_WAITER_TIMEOUT_SECONDS if wait_timeout is None else wait_timeout
    deadline = time.monotonic() + max(0.0, resolved_wait)

    def _stamp(out: dict) -> dict:
        # How long the CALLER blocked on capacity evidence. #51's 5.3s
        # queries could not be attributed without this number.
        out["probe_wait_ms"] = round((time.monotonic() - started_at) * 1000, 1)
        return out

    with _hnsw_capacity_condition:
        while True:
            cached = _hnsw_capacity_cache.get(key)
            if cached is not None:
                age = time.monotonic() - cached[0]
                if age <= _HNSW_CAPACITY_CACHE_TTL_SECONDS:
                    current_key = _hnsw_capacity_probe_key(palace_path, collection_name)
                    if current_key != key:
                        key = current_key
                        flight_key = key[:2]
                        continue
                    return _stamp(dict(cached[1]))
            now = time.monotonic()
            flight = _hnsw_capacity_inflight.get(flight_key)
            if flight is not None and (flight["key"] != key or now >= flight["expires_at"]):
                _hnsw_capacity_inflight.pop(flight_key, None)
                _hnsw_capacity_condition.notify_all()
                if flight["key"] == key:
                    return _stamp(
                        _degrade_or_fail_closed(
                            "probe_lease_expired",
                            "HNSW capacity probe exceeded its bounded lifetime; "
                            "vector search is disabled until fresh capacity evidence "
                            "is available",
                            key,
                        )
                    )
                flight = None
            if flight is None:
                token = object()
                flight = {
                    "token": token,
                    "key": key,
                    "expires_at": now + _HNSW_CAPACITY_PROBE_TIMEOUT_SECONDS,
                }
                _hnsw_capacity_inflight[flight_key] = flight
                try:
                    threading.Thread(
                        target=_run_hnsw_capacity_probe,
                        args=(key, flight_key, token, palace_path, collection_name),
                        name="mempalace-hnsw-capacity-probe",
                        daemon=True,
                    ).start()
                except RuntimeError:
                    _hnsw_capacity_inflight.pop(flight_key, None)
                    return _stamp(
                        _degrade_or_fail_closed(
                            "probe_worker_unavailable",
                            "HNSW capacity probe worker could not start; vector search is disabled",
                            key,
                        )
                    )
            remaining = min(deadline, flight["expires_at"]) - time.monotonic()
            if remaining <= 0:
                return _stamp(
                    _degrade_or_fail_closed(
                        "probe_still_running",
                        "HNSW capacity probe is still running; vector search is disabled "
                        "until fresh capacity evidence is available",
                        key,
                    )
                )
            _hnsw_capacity_condition.wait(timeout=remaining)


def _invalidate_hnsw_capacity_probe_cache() -> None:
    """Invalidate completed evidence without disrupting an active probe.

    Also drops the proven-healthy record: after a reconnect or repair the
    next caller must fail closed on a slow probe rather than coast on
    evidence gathered before the palace changed underneath it.
    """
    global _hnsw_capacity_generation, _hnsw_capacity_proven
    with _hnsw_capacity_condition:
        _hnsw_capacity_cache.clear()
        _hnsw_capacity_proven = None
        _hnsw_capacity_generation += 1
    # The pickle-identity memo one level down is keyed on file identity, so
    # it is already correct across a rebuild; clearing it keeps "invalidate
    # everything" honest rather than partially true.
    _clear_hnsw_element_count_memo()
    reset_hnsw_capacity_cache()


def _refresh_vector_disabled_flag(
    *,
    wait_timeout: Optional[float] = None,
) -> None:
    """Re-run the HNSW capacity probe and update the module-level flag.

    The underlying sqlite/pickle scan is single-flight and briefly cached by
    database identity. It never opens Chroma. Probe failure or waiter timeout
    fails closed by keeping vector search disabled.
    """
    global _vector_disabled, _vector_disabled_reason, _vector_disabled_code
    global _vector_capacity_status
    global _vector_state_changed_at, _vector_state_changed_monotonic
    global _vector_state_transitions
    if not _is_chroma_backend():
        with _hnsw_capacity_condition:
            _vector_disabled = False
            _vector_disabled_reason = ""
            _vector_disabled_code = ""
            _vector_capacity_status = None
        return
    info = _cached_hnsw_capacity_status(
        _config.palace_path,
        _config.collection_name,
        wait_timeout=wait_timeout,
    )
    with _hnsw_capacity_condition:
        _vector_capacity_status = info
        healthy = _capacity_is_proven_healthy(info)

        def _mark_transition() -> str:
            """Stamp the new state and return how long the previous one held."""
            global _vector_state_changed_at, _vector_state_changed_monotonic
            global _vector_state_transitions
            held = time.monotonic() - _vector_state_changed_monotonic
            _vector_state_transitions += 1
            _vector_state_changed_at = datetime.now().astimezone().isoformat()
            _vector_state_changed_monotonic = time.monotonic()
            return f"{held:.1f}s"

        if not healthy:
            code = _hnsw_reason_code(info)
            if not _vector_disabled:
                held = _mark_transition()
                logger.warning(
                    "HNSW capacity is not proven healthy (code=%s: %s) — routing search "
                    "to BM25-only sqlite fallback (transition #%d, previous state held "
                    "%s). Run `mempalace repair` to restore vector search.",
                    code,
                    info.get("message", "unknown"),
                    _vector_state_transitions,
                    held,
                )
            _vector_disabled = True
            _vector_disabled_reason = info.get("message", "")
            _vector_disabled_code = code
        else:
            if _vector_disabled:
                held = _mark_transition()
                logger.info(
                    "HNSW capacity within tolerance (%s) — vector search re-enabled "
                    "(transition #%d, previous state held %s)",
                    info.get("message", ""),
                    _vector_state_transitions,
                    held,
                )
            _vector_disabled = False
            _vector_disabled_reason = ""
            _vector_disabled_code = ""
