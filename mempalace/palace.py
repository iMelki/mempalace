"""
palace.py — Shared palace operations.

Consolidates collection access patterns used by both miners and the MCP server.
"""

import contextlib
import hashlib
import logging
import math
import os
import re
import sys
import time

from .backends.chroma import ChromaBackend
from .palace_identity import (
    PalaceIdentity,
    capture_palace_identity,
    lock_digest,
    require_file_ids_under,
)

_LOGGER = logging.getLogger(__name__)

SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    "dist",
    "build",
    ".next",
    "coverage",
    ".mempalace",
    ".ruff_cache",
    ".mypy_cache",
    ".pytest_cache",
    ".cache",
    ".tox",
    ".nox",
    ".idea",
    ".vscode",
    ".ipynb_checkpoints",
    ".eggs",
    "htmlcov",
    "target",
}

_DEFAULT_BACKEND = ChromaBackend()


def reset_default_backend() -> None:
    """Drop every client cached by the process-wide default backend.

    ``_DEFAULT_BACKEND`` is a module-level singleton shared by every miner
    and MCP call in the process, so its client cache never naturally clears.
    mempalace#41 measured a full test-suite run ending with 110 live
    ``PersistentClient`` objects because nothing called this between tests.

    This is a test-lifecycle primitive: the autouse ``_reset_mcp_cache``
    fixture in ``tests/conftest.py`` calls it alongside the existing
    ``ChromaBackend._quarantined_paths`` clear. A production caller must first
    coordinate all in-flight work that could hold a collection/client; this
    helper intentionally does not provide that runtime ownership protocol.
    """
    _DEFAULT_BACKEND.reset()


# Schema version for drawer normalization. Bump when the normalization
# pipeline changes in a way that existing drawers should be rebuilt to pick up
# (e.g., new noise-stripping rules). `file_already_mined` treats drawers with
# a missing or stale `normalize_version` as "not mined", so the next mine pass
# silently rebuilds them — users don't need to manually erase + re-mine.
#
# v2 (2026-04): introduced strip_noise() for Claude Code JSONL; previous
#               drawers stored system tags / hook chrome verbatim.
NORMALIZE_VERSION = 2


def get_collection(
    palace_path: str,
    collection_name: str = "mempalace_drawers",
    create: bool = True,
):
    """Get the palace collection through the backend layer."""
    return _DEFAULT_BACKEND.get_collection(
        palace_path,
        collection_name=collection_name,
        create=create,
    )


def get_closets_collection(palace_path: str, create: bool = True):
    """Get the closets collection — the searchable index layer."""
    return get_collection(palace_path, collection_name="mempalace_closets", create=create)


CLOSET_CHAR_LIMIT = 1500  # fill closet until ~1500 chars, then start a new one
CLOSET_EXTRACT_WINDOW = 5000  # how many chars of source content to scan for entities/topics

# Common capitalized words that look like proper nouns but are usually
# sentence-starters or filler. Filtered out of entity extraction.
_ENTITY_STOPLIST = frozenset(
    {
        "The",
        "This",
        "That",
        "These",
        "Those",
        "When",
        "Where",
        "What",
        "Why",
        "Who",
        "Which",
        "How",
        "After",
        "Before",
        "Then",
        "Now",
        "Here",
        "There",
        "And",
        "But",
        "Or",
        "Yet",
        "So",
        "If",
        "Else",
        "Yes",
        "No",
        "Maybe",
        "Okay",
        "User",
        "Assistant",
        "System",
        "Tool",
        "Monday",
        "Tuesday",
        "Wednesday",
        "Thursday",
        "Friday",
        "Saturday",
        "Sunday",
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    }
)


_CANDIDATE_RX_CACHE = None


def _candidate_entity_words(text: str, *, entity_languages=None) -> list:
    """Find entity candidate words using i18n-aware patterns.

    Uses the same candidate_patterns as entity_detector (loaded from locale
    JSON files via get_entity_patterns), so non-Latin names (Cyrillic,
    accented Latin, etc.) are detected alongside ASCII names.
    """
    global _CANDIDATE_RX_CACHE
    use_default_cache = entity_languages is None
    if use_default_cache and _CANDIDATE_RX_CACHE is not None:
        rxs = _CANDIDATE_RX_CACHE
    else:
        if entity_languages is None:
            from .config import MempalaceConfig

            entity_languages = MempalaceConfig().entity_languages
        from .i18n import get_entity_patterns

        patterns = get_entity_patterns(entity_languages)
        rxs = []
        for pat in patterns["candidate_patterns"]:
            try:
                rxs.append(re.compile(pat))
            except re.error:
                continue
        if use_default_cache:
            _CANDIDATE_RX_CACHE = rxs
    words = []
    for rx in rxs:
        words.extend(rx.findall(text))
    return words


def build_closet_lines(
    source_file,
    drawer_ids,
    content,
    wing,
    room,
    *,
    entity_languages=None,
):
    """Build compact closet pointer lines from drawer content.

    Returns a LIST of lines (not joined). Each line is one complete topic
    pointer — never split across closets.

    Format: topic|entities|→drawer_ids
    """
    import re
    from pathlib import Path

    drawer_ref = ",".join(drawer_ids[:3])
    window = content[:CLOSET_EXTRACT_WINDOW]

    # Extract proper nouns (2+ occurrences). Uses i18n-aware patterns so
    # non-Latin names (Cyrillic, accented Latin, etc.) are also detected.
    words = _candidate_entity_words(window, entity_languages=entity_languages)
    word_freq = {}
    for w in words:
        if w in _ENTITY_STOPLIST:
            continue
        word_freq[w] = word_freq.get(w, 0) + 1
    entities = sorted(
        [w for w, c in word_freq.items() if c >= 2],
        key=lambda w: -word_freq[w],
    )[:5]
    entity_str = ";".join(entities) if entities else ""

    # Extract key phrases — action verbs + context
    topics = []
    for pattern in [
        r"(?:built|fixed|wrote|added|pushed|tested|created|decided|migrated|reviewed|deployed|configured|removed|updated)\s+[\w\s]{3,40}",
    ]:
        topics.extend(re.findall(pattern, window, re.IGNORECASE))
    # Also grab section headers if present
    for header in re.findall(r"^#{1,3}\s+(.{5,60})$", window, re.MULTILINE):
        topics.append(header.strip())
    # Dedupe preserving order
    topics = list(dict.fromkeys(t.strip().lower() for t in topics))[:12]

    # Extract quotes
    quotes = re.findall(r'"([^"]{15,150})"', window)

    # Build pointer lines — each one is atomic, never split
    lines = []
    for topic in topics:
        lines.append(f"{topic}|{entity_str}|→{drawer_ref}")
    for quote in quotes[:3]:
        lines.append(f'"{quote}"|{entity_str}|→{drawer_ref}')

    # Always have at least one line
    if not lines:
        name = Path(source_file).stem[:40]
        lines.append(f"{wing}/{room}/{name}|{entity_str}|→{drawer_ref}")

    return lines


def purge_file_closets(closets_col, source_file: str) -> None:
    """Delete every closet associated with ``source_file``.

    Call this before ``upsert_closet_lines`` on a re-mine so stale topics
    from a prior schema/version don't survive in the closet collection.
    Mirrors the drawer-purge step in process_file().
    """
    try:
        closets_col.delete(where={"source_file": source_file})
    except Exception:
        pass


def upsert_closet_lines(closets_col, closet_id_base, lines, metadata):
    """Write topic lines to closets, packed greedily without splitting a line.

    Closets are deterministically numbered (``..._01``, ``..._02``, …) and
    each ``upsert`` fully overwrites the prior content at that ID. Callers
    are expected to ``purge_file_closets`` first when re-mining a source
    file so stale-numbered closets from larger prior runs don't leak.

    Returns the number of closets written.
    """
    closet_num = 1
    current_lines: list = []
    current_chars = 0
    closets_written = 0

    def _flush():
        nonlocal closets_written
        if not current_lines:
            return
        closet_id = f"{closet_id_base}_{closet_num:02d}"
        text = "\n".join(current_lines)
        closets_col.upsert(documents=[text], ids=[closet_id], metadatas=[metadata])
        closets_written += 1

    for line in lines:
        line_len = len(line)
        # Would this line fit whole in the current closet?
        if current_chars > 0 and current_chars + line_len + 1 > CLOSET_CHAR_LIMIT:
            _flush()
            closet_num += 1
            current_lines = []
            current_chars = 0

        current_lines.append(line)
        current_chars += line_len + 1  # +1 for newline

    _flush()
    return closets_written


# mine_lock's Windows path (msvcrt.locking(LK_LOCK)) retries roughly 10
# times at ~1s intervals before raising OSError — a ~10s hard cliff that is
# NOT a RuntimeError, so it escapes any `pytest.raises(RuntimeError, ...)`
# guard around the code that eventually calls this. mempalace#41 measured a
# worst-case acquisition of 4.0s under full-suite load — only ~2.5x headroom
# against that cliff, the tightest margin found anywhere on this path. Log
# when acquisition crosses this threshold so a real approach to the cliff is
# caught in the logs before it ever fires, rather than discovered after the
# fact from a mysterious OSError. Overridable via env var for local tuning.
def _read_positive_finite_float_from_env(
    name: str,
    default: float,
    *,
    maximum: float = 9.0,
) -> float:
    """Return a safe diagnostic threshold without making module import fragile.

    This value gates warnings only, but an invalid environment value must not
    crash a miner at startup or turn a finite warning threshold into a value
    that can never be reached before the documented ~10-second Windows lock
    acquisition cliff. Do not include the raw configuration value in the log
    because environment strings may carry sensitive local context.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        configured = float(raw)
    except (TypeError, ValueError):
        _LOGGER.warning("Ignoring invalid configured lock threshold for %s; using default.", name)
        return default
    if not math.isfinite(configured) or configured <= 0 or configured > maximum:
        _LOGGER.warning(
            "Ignoring out-of-range configured lock threshold for %s; using default.", name
        )
        return default
    return configured


_MINE_LOCK_WARN_THRESHOLD_SECONDS = _read_positive_finite_float_from_env(
    "MEMPALACE_MINE_LOCK_WARN_THRESHOLD_SECONDS", 2.0, maximum=9.0
)

# Running counters for mine_lock attempts, readable by tests and diagnostics
# without scraping logs. Failed acquisition attempts are included deliberately:
# the Windows msvcrt retry cliff raises before a caller gets the lock. This is
# best-effort observability, not a correctness primitive.
_MINE_LOCK_STATS = {
    "attempts": 0,
    "successful_acquisitions": 0,
    "failed_acquisitions": 0,
    "max_attempt_seconds": 0.0,
    "max_successful_acquire_seconds": 0.0,
}


def get_mine_lock_stats() -> dict:
    """Return a snapshot of ``mine_lock`` attempt counters and durations."""
    return dict(_MINE_LOCK_STATS)


def reset_mine_lock_stats() -> None:
    """Reset the ``mine_lock`` attempt counters (test-only)."""
    _MINE_LOCK_STATS.update(
        {
            "attempts": 0,
            "successful_acquisitions": 0,
            "failed_acquisitions": 0,
            "max_attempt_seconds": 0.0,
            "max_successful_acquire_seconds": 0.0,
        }
    )


def _record_mine_lock_attempt(*, acquired: bool, elapsed_seconds: float) -> None:
    """Record one acquisition attempt, including a raised lock operation."""
    _MINE_LOCK_STATS["attempts"] += 1
    if acquired:
        _MINE_LOCK_STATS["successful_acquisitions"] += 1
        if elapsed_seconds > _MINE_LOCK_STATS["max_successful_acquire_seconds"]:
            _MINE_LOCK_STATS["max_successful_acquire_seconds"] = elapsed_seconds
    else:
        _MINE_LOCK_STATS["failed_acquisitions"] += 1
    if elapsed_seconds > _MINE_LOCK_STATS["max_attempt_seconds"]:
        _MINE_LOCK_STATS["max_attempt_seconds"] = elapsed_seconds


@contextlib.contextmanager
def mine_lock(source_file: str):
    """Cross-platform file lock for mine operations.

    Prevents multiple agents from mining the same file simultaneously,
    which causes duplicate drawers when the delete+insert cycle interleaves.

    Lock-path sentinels intentionally persist after release. Advisory locks
    are tied to the opened file identity: on POSIX, unlinking while another
    contender already has the old file open can leave that contender waiting
    on an unlinked inode while a later caller creates and locks a new inode.
    That splits the exclusivity boundary. Closing the descriptor releases the
    OS lock safely; any retention cleanup must be separately serialized and
    prove that no contender can still hold or open the path.
    """
    lock_dir = os.path.join(os.path.expanduser("~"), ".mempalace", "locks")
    os.makedirs(lock_dir, exist_ok=True)
    source_lock_key = hashlib.sha256(source_file.encode()).hexdigest()[:16]
    lock_path = os.path.join(lock_dir, source_lock_key + ".lock")

    lf = open(lock_path, "w")
    acquire_started = time.monotonic()
    acquired = False
    try:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lf, fcntl.LOCK_EX)
            acquired = True
        finally:
            acquire_elapsed = time.monotonic() - acquire_started
            _record_mine_lock_attempt(acquired=acquired, elapsed_seconds=acquire_elapsed)
            if acquire_elapsed >= _MINE_LOCK_WARN_THRESHOLD_SECONDS:
                _LOGGER.warning(
                    "mine_lock acquisition %s after %.3fs for source lock %s — approaching the "
                    "~10s msvcrt OSError cliff on Windows (mempalace#41)",
                    "succeeded" if acquired else "failed",
                    acquire_elapsed,
                    source_lock_key,
                )

        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lf, fcntl.LOCK_UN)
            except Exception:
                pass
        lf.close()


class MineAlreadyRunning(RuntimeError):
    """Raised when another `mempalace mine` already holds the per-palace lock."""


class PalaceNotFound(FileNotFoundError):
    """Raised when a writer that must not create a palace is pointed at a missing one."""


def legacy_palace_lock_digest(resolved_path: str) -> str:
    """Lock name used before file-identity keys.

    Those releases name the palace lock ``sha256(normcase(realpath(path)))[:16]``.
    That is one spelling. A relative path, a symlink, and the absolute path share
    it when ``realpath`` returns the same string. A process still running one of
    those releases takes only that file. Current writers take it and the
    file-identity lock, legacy name first.

    An older process whose path does not ``realpath`` to this same string has a
    different legacy name for the same directory. That split is the old lock's
    own limit. Drain those processes before the file-identity lock is treated as
    the only exclusion boundary.
    """
    return hashlib.sha256(os.path.normcase(resolved_path).encode()).hexdigest()[:16]


def _acquire_nonblocking_lock(lf, resolved: str) -> None:
    if os.name == "nt":
        import msvcrt

        try:
            msvcrt.locking(lf.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise MineAlreadyRunning(
                f"another `mempalace mine` is already running against {resolved}"
            ) from exc
        return
    import fcntl

    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise MineAlreadyRunning(
            f"another `mempalace mine` is already running against {resolved}"
        ) from exc


def _release_lock(lf) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lf, fcntl.LOCK_UN)
    except Exception:
        pass


@contextlib.contextmanager
def mine_palace_lock(palace_path, *, create: bool = True):
    """Per-palace non-blocking lock around the full `mine` pipeline.

    The per-file `mine_lock` only protects delete+insert interleave for a
    single source; it does not prevent N copies of `mempalace mine <dir>`
    from being spawned concurrently by hooks. When that happens, each copy
    drives ChromaDB HNSW inserts in parallel against the same palace,
    which (combined with chromadb's multi-threaded ParallelFor) can
    corrupt the HNSW graph and produce sparse link_lists.bin blowups.

    The lock file is keyed by the palace directory's file identity,
    ``(st_dev, st_ino)``, so mines against *different* palaces can still run
    in parallel; we only serialize writes into the same palace, which is the
    correctness boundary.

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

    ``palace_path`` is a path string (resolved once, here, into an identity) or the
    :class:`PalaceIdentity` a collection was opened on. An identity is never re-resolved:
    once the lock is held it is verified, and the lock is refused with
    ``PalaceIdentityError`` if the directory is no longer the one that was opened.

    The context manager yields the :class:`PalaceIdentity` it locked and verified. A caller
    that goes on to write binds exactly that identity (``managed_write_scope`` does); it never
    stats the path again.

    The file-identity name and the pre-identity path name are different files, so a
    current process and a process still running the previous release would otherwise
    both hold "the" palace lock. This takes the legacy path lock first and the
    file-identity lock second, and it does not enter the body until both are held.
    The legacy name is ``normcase(realpath)`` of the settled directory, the one
    spelling an older release computes when its path resolves here. The order is
    fixed so two current processes cannot deadlock on the pair.

    Its lock-path sentinel persists for the same reason as ``mine_lock``:
    deleting a path while another process may still have the previous file
    identity open can split the cross-process exclusion boundary. Descriptor
    close releases the lock; any retention policy is separate from locking.
    """
    lock_dir = os.path.join(os.path.expanduser("~"), ".mempalace", "locks")
    # The lock directory is created only after the target is captured and validated: a
    # missing target must be refused before anything exists, and creating the lock directory
    # first would create a target that is, or lies under, that directory.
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
    resolved = identity.path
    palace_key = lock_digest(identity.key)
    # The legacy name is exactly what an older release computes from this directory.
    legacy_key = legacy_palace_lock_digest(resolved)
    os.makedirs(lock_dir, exist_ok=True)
    identity_path = os.path.join(lock_dir, f"mine_palace_{palace_key}.lock")
    legacy_path = os.path.join(lock_dir, f"mine_palace_{legacy_key}.lock")
    # Legacy first, then the file-identity lock. A hash collision is one file, locked once.
    lock_paths = [legacy_path]
    if os.path.normcase(os.path.abspath(identity_path)) != os.path.normcase(
        os.path.abspath(legacy_path)
    ):
        lock_paths.append(identity_path)

    handles = []
    acquired = []
    try:
        for path in lock_paths:
            lf = open(path, "w")
            handles.append(lf)
            _acquire_nonblocking_lock(lf, resolved)
            acquired.append(lf)
        identity.verify(for_write=True)  # hold the locks first, then refuse if the directory moved
        yield identity
    finally:
        for lf in reversed(acquired):
            _release_lock(lf)
        for lf in handles:
            lf.close()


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
    from .write_receipts import managed_write_scope

    def lock_factory(target):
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


def file_already_mined(collection, source_file: str, check_mtime: bool = False) -> bool:
    """Check if a file has already been filed in the palace.

    Returns False (so the file gets re-mined) when:
      - no drawers exist for this source_file
      - the stored `normalize_version` is missing or older than the current
        schema (triggers silent rebuild after a normalization upgrade)
      - `check_mtime=True` and the file's mtime differs from the stored one

    When check_mtime=True (used by project miner), also re-mines on content
    change. When check_mtime=False (used by convo miner), transcripts are
    assumed immutable, so only the version gate triggers a rebuild.
    """
    try:
        results = collection.get(where={"source_file": source_file}, limit=1)
        if not results.get("ids"):
            return False
        stored_meta = results.get("metadatas", [{}])[0] or {}
        # Pre-v2 drawers have no version field — treat them as stale.
        stored_version = stored_meta.get("normalize_version", 1)
        if stored_version < NORMALIZE_VERSION:
            return False
        if check_mtime:
            stored_mtime = stored_meta.get("source_mtime")
            if stored_mtime is None:
                return False
            current_mtime = os.path.getmtime(source_file)
            return abs(float(stored_mtime) - current_mtime) < 0.001
        return True
    except Exception:
        return False
