#!/usr/bin/env python3
"""
MemPalace MCP Server — read/write palace access for Claude Code
================================================================
Install: claude mcp add mempalace -- mempalace-mcp [--palace /path/to/palace]

Tools (read):
  mempalace_status          — total drawers, wing/room breakdown
  mempalace_list_wings      — all wings with drawer counts
  mempalace_list_rooms      — rooms within a wing
  mempalace_get_taxonomy    — full wing → room → count tree
  mempalace_search          — semantic search, optional wing/room filter
  mempalace_check_duplicate — check if content already exists before filing

Tools (write):
  mempalace_add_drawer      — file verbatim content into a wing/room
  mempalace_delete_drawer   — remove a drawer by ID

Tools (maintenance):
  mempalace_reconnect       — force cache invalidation and reconnect after external writes
"""

import os
import sys

# --- MCP stdio protection (issue #225) -----------------------------------
# The MCP protocol multiplexes JSON-RPC over stdio: stdout MUST carry only
# valid JSON-RPC messages, stderr is for human-readable logs. Some
# transitive dependencies (chromadb → onnxruntime, posthog telemetry) print
# banners and error messages directly to stdout — sometimes at C level —
# which breaks Claude Desktop's JSON parser. Redirect stdout → stderr at
# both the Python and file-descriptor level before heavy imports, then
# restore the real stdout in main() before entering the protocol loop.
_REAL_STDOUT = sys.stdout
_REAL_STDOUT_FD = None
try:
    _REAL_STDOUT_FD = os.dup(1)
    os.dup2(2, 1)
except (OSError, AttributeError):
    # Environments without fd-level stdio (embedded interpreters, some test
    # harnesses). The Python-level redirect below still applies.
    pass
sys.stdout = sys.stderr

import argparse  # noqa: E402  (deferred until after stdio protection above)
import json  # noqa: E402
import logging  # noqa: E402
import hashlib  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from datetime import date, datetime  # noqa: E402
from functools import wraps  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Optional  # noqa: E402

from .config import (  # noqa: E402
    MempalaceConfig,
    sanitize_kg_value,
    sanitize_name,
    sanitize_content,
)
from .version import __version__  # noqa: E402
from chromadb.errors import NotFoundError as _ChromaNotFoundError  # noqa: E402

try:  # noqa: E402
    from chromadb.errors import InvalidCollectionException as _ChromaInvalidCollectionError
except ImportError:  # pragma: no cover - older chromadb versions
    _ChromaInvalidCollectionError = _ChromaNotFoundError

from .backends.chroma import (  # noqa: E402
    ChromaBackend,
    ChromaCollection,
    _HNSW_BLOAT_GUARD,
    _clear_hnsw_element_count_memo,
    _pin_hnsw_threads,
    _vector_segment_id,
    hnsw_capacity_status,
)
from .palace_identity import PalaceIdentityError  # noqa: E402
from .query_sanitizer import sanitize_query  # noqa: E402
from .searcher import search_memories  # noqa: E402
from .palace import MineAlreadyRunning, mine_palace_lock  # noqa: E402
from .write_receipts import (  # noqa: E402
    _collection_rows_for_ids,
    current_managed_write_identity,
    managed_write_scope,
)
from .mcp_managed_writes import (  # noqa: E402
    ManagedMcpMutationService,
    validate_source_id,
)
from .mcp_dispatch import (  # noqa: E402
    ToolDispatchError,
    dispatch_tool,
    list_tool_specs,
)
from .palace_graph import (  # noqa: E402
    traverse,
    find_tunnels,
    graph_stats,
    create_tunnel,
    list_tunnels,
    delete_tunnel,
    follow_tunnels,
)

from .knowledge_graph import KnowledgeGraph  # noqa: E402

# Timestamps are not decoration here: #51 (vector search flapping on and
# off) could only be diagnosed by hand-counting bare log lines across a
# ~3h bridge lifetime, because nothing in the bridge log carried a clock.
# This is the ONLY logging configuration in the package — every other
# module inherits this root handler — and uvicorn's own dictConfig runs
# with ``disable_existing_loggers=False`` and defines only the ``uvicorn*``
# loggers, so it neither overrides nor supplies this format.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s.%(msecs)03d %(levelname)s %(name)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
    stream=sys.stderr,
)
logger = logging.getLogger("mempalace_mcp")


def _parse_args():
    parser = argparse.ArgumentParser(description="MemPalace MCP Server")
    parser.add_argument(
        "--palace",
        metavar="PATH",
        help="Path to the palace directory (overrides config file and env var)",
    )
    args, unknown = parser.parse_known_args()
    if unknown:
        logger.debug("Ignoring unknown args: %s", unknown)
    return args


_args = _parse_args()

if _args.palace:
    os.environ["MEMPALACE_PALACE_PATH"] = os.path.abspath(_args.palace)

_config = MempalaceConfig()
# Only override KG path when --palace is explicitly provided; otherwise use
# KnowledgeGraph's default (~/.mempalace/knowledge_graph.sqlite3).
if _args.palace:
    _kg = KnowledgeGraph(db_path=os.path.join(_config.palace_path, "knowledge_graph.sqlite3"))
else:
    _kg = KnowledgeGraph()


_client_cache = None
# A replaced client that a write request refused to hand off under the old palace's lock;
# the next open outside such a request gives it back before opening the replacement.
_superseded_client = None
_collection_cache = None
_collection_cache_lock = threading.RLock()
_palace_db_inode = 0  # inode of chroma.sqlite3 at cache time
_palace_db_mtime = 0.0  # mtime of chroma.sqlite3 at cache time

# ── Vector-search disabled flag (#1222) ──────────────────────────────────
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
# always outranks stale positive evidence — that is the #1222 guard.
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
            # outrank stale positive evidence — this is the #1222 guard.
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
    info = _cached_hnsw_capacity_status(
        _config.palace_path,
        "mempalace_drawers",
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


# ==================== WRITE-AHEAD LOG ====================
# Every write operation is logged to a JSONL file before execution.
# This provides an audit trail for detecting memory poisoning and
# enables review/rollback of writes from external or untrusted sources.

_WAL_DIR = Path(os.path.expanduser("~/.mempalace/wal"))
_WAL_DIR.mkdir(parents=True, exist_ok=True)
try:
    _WAL_DIR.chmod(0o700)
except (OSError, NotImplementedError):
    pass
_WAL_FILE = _WAL_DIR / "write_log.jsonl"
# Atomically create WAL file with restricted permissions (no TOCTOU race).
# os.open with O_CREAT|O_WRONLY and mode 0o600 creates the file if absent
# or opens it if present, both in a single syscall.
try:
    _fd = os.open(str(_WAL_FILE), os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(_fd)
except (OSError, NotImplementedError):
    pass

# Keys whose values should be redacted in WAL entries to avoid logging sensitive content
_WAL_REDACT_KEYS = frozenset(
    {"content", "content_preview", "document", "entry", "entry_preview", "query", "text"}
)


def _wal_log(operation: str, params: dict, result: dict = None):
    """Append a write operation to the write-ahead log."""
    # Redact sensitive content from params before logging
    safe_params = {}
    for k, v in params.items():
        if k in _WAL_REDACT_KEYS:
            safe_params[k] = f"[REDACTED {len(v)} chars]" if isinstance(v, str) else "[REDACTED]"
        else:
            safe_params[k] = v
    entry = {
        "timestamp": datetime.now().isoformat(),
        "operation": operation,
        "params": safe_params,
        "result": result,
    }
    try:
        fd = os.open(str(_WAL_FILE), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, default=str) + "\n")
    except Exception as e:
        logger.error(f"WAL write failed: {e}")


def _get_client():
    """Serialize client identity checks and construction within this process."""
    with _collection_cache_lock:
        return _get_client_locked()


def _get_client_locked():
    """Return a ChromaDB PersistentClient, reconnecting if the database changed on disk.

    Detects palace rebuilds (repair/nuke/purge) by checking the inode of
    chroma.sqlite3.  A full rebuild replaces the file, changing the inode.
    Also detects external writes (scripts, CLI) via mtime changes — the
    inode check alone misses in-place modifications that invalidate the
    in-memory HNSW index.

    Note: FAT/exFAT may return 0 for st_ino — the ``current_inode != 0``
    guard skips reconnect detection on those filesystems (safe fallback).
    """
    global \
        _client_cache, \
        _collection_cache, \
        _palace_db_inode, \
        _palace_db_mtime, \
        _metadata_cache, \
        _metadata_cache_time, \
        _superseded_client
    db_path = os.path.join(_config.palace_path, "chroma.sqlite3")
    try:
        st = os.stat(db_path)
        current_inode = st.st_ino
        current_mtime = st.st_mtime
    except OSError:
        current_inode = 0
        current_mtime = 0.0

    # If the DB file disappeared (e.g. during rebuild) but we have a cached
    # collection, invalidate so we don't serve stale data.  Without this,
    # both stored and current values are 0 on the first call after deletion,
    # making inode_changed and mtime_changed both False.
    superseded = _superseded_client
    if not os.path.isfile(db_path) and _collection_cache is not None:
        superseded, _client_cache = _client_cache, None
        _collection_cache = None
        _palace_db_inode = 0
        _palace_db_mtime = 0.0
        # Fall through to normal reconnect which will handle missing DB

    inode_changed = current_inode != 0 and current_inode != _palace_db_inode
    mtime_changed = current_mtime != 0.0 and abs(current_mtime - _palace_db_mtime) > 0.01

    if _client_cache is None or inode_changed or mtime_changed:
        # Run the HNSW capacity probe BEFORE chromadb opens the segment —
        # if the index is severely undersized, segment load can segfault
        # the whole MCP server (#1222). The probe is pure sqlite +
        # metadata-pickle read; never touches the HNSW binary files.
        _refresh_vector_disabled_flag()
        if _vector_disabled:
            raise RuntimeError(_vector_disabled_reason or "HNSW capacity is not proven healthy")
        superseded = _client_cache if _client_cache is not None else superseded
        try:
            client = ChromaBackend.make_client(_config.palace_path)
        except PalaceIdentityError:
            if superseded is None:
                raise
            locked = current_managed_write_identity()
            if locked is not None:
                # A write request holds the lock of the directory it opened. If the path
                # now holds another one, the retry would open it (and the request could
                # then create a collection or apply settings there) under a lock it does
                # not hold: refuse, and leave the handoff to a request outside the scope.
                try:
                    locked.verify()
                except PalaceIdentityError:
                    _client_cache = None
                    _collection_cache = None
                    _superseded_client = superseded
                    raise
            # A replacement directory took the palace path. The backend refuses to open it
            # while a handle on the old directory's system is open, and the MCP cache owns
            # one: give it back, then open once more. Any other owner still refuses.
            _client_cache = None
            _collection_cache = None
            _superseded_client = None
            ChromaBackend._release_superseded_client(superseded)
            superseded = None
            # The capacity verdict above may describe a directory other than the one the
            # retry opens: prove the instance actually opened, before Chroma loads it.
            _refresh_vector_disabled_flag()
            if _vector_disabled:
                raise RuntimeError(_vector_disabled_reason or "HNSW capacity is not proven healthy")
            client = ChromaBackend.make_client(_config.palace_path)
        _client_cache = client
        _collection_cache = None
        _metadata_cache = None
        _metadata_cache_time = 0
        _record_palace_db_identity()
        # Same directory: the new client already holds its own reference, so giving the
        # replaced one back cannot stop the shared system under a caller.
        _superseded_client = None
        if superseded is not client:
            ChromaBackend._release_superseded_client(superseded)
    return _client_cache


def _record_palace_db_identity() -> None:
    """Record DB identity after local Chroma open/pinning mutations settle."""
    global _palace_db_inode, _palace_db_mtime
    db_path = os.path.join(_config.palace_path, "chroma.sqlite3")
    try:
        stat = os.stat(db_path)
        _palace_db_inode = stat.st_ino
        _palace_db_mtime = stat.st_mtime
    except OSError:
        _palace_db_inode = 0
        _palace_db_mtime = 0.0


def _get_collection(create=False, with_embedding=True):
    """Serialize Chroma collection open/pinning and return the process cache."""
    with _collection_cache_lock:
        return _get_collection_locked(create=create, with_embedding=with_embedding)


def _get_collection_locked(create=False, with_embedding=True):
    """Return the ChromaDB collection, caching the client between calls."""
    global _collection_cache, _metadata_cache, _metadata_cache_time
    try:
        client = _get_client()
        # ChromaDB 1.x persists the EF *identity* (its ``name()``) with the
        # collection but not the EF *instance/configuration*. So a reader or
        # writer that omits ``embedding_function=`` silently gets chromadb's
        # built-in ``DefaultEmbeddingFunction`` — its ``name()`` matches the
        # one we spoof in ``mempalace.embedding`` (both report ``"default"``,
        # the identity check passes), but the *provider list* is chromadb's
        # default rather than the user's resolved device. On bleeding-edge
        # interpreters (#1299: python 3.14 + chromadb 1.5.x on Apple Silicon)
        # that default provider selection can SIGSEGV the host process on
        # first ``col.add()``. The miner / Stop hook ingest path avoids this
        # because it routes through ``ChromaBackend.get_collection``, which
        # resolves the EF via ``ChromaBackend._resolve_embedding_function``;
        # the MCP server bypassed that abstraction. Resolve the EF inside the
        # branches that actually open a collection so warm-cache reads stay
        # zero-cost. Reuse the backend helper so the two call sites can't
        # drift on logging or fallback semantics.
        if create:
            ef_kwargs = {}
            if with_embedding:
                ef = ChromaBackend._resolve_embedding_function()
                ef_kwargs = {"embedding_function": ef} if ef is not None else {}
            # hnsw:num_threads=1 disables ChromaDB's multi-threaded ParallelFor
            # HNSW insert path, which has a race in repairConnectionsForUpdate /
            # addPoint (see issues #974, #965). Set via metadata on fresh
            # collections and re-applied via _pin_hnsw_threads() for legacy
            # palaces whose collections were created before this fix (the
            # runtime config does not persist cross-process in chromadb 1.5.x,
            # so the retrofit runs every time _get_collection opens a cache).
            #
            # ChromaDB 1.5.x's Rust binding SIGSEGVs when get_or_create_collection
            # is called with metadata that differs from what's stored. The split
            # below skips the metadata-comparison codepath for existing
            # collections, mirroring the backend-layer fix from #1262.
            try:
                raw = client.get_collection(_config.collection_name, **ef_kwargs)
            except (_ChromaNotFoundError, _ChromaInvalidCollectionError):
                raw = client.create_collection(
                    _config.collection_name,
                    metadata={
                        "hnsw:space": "cosine",
                        "hnsw:num_threads": 1,
                        **_HNSW_BLOAT_GUARD,
                    },
                    **ef_kwargs,
                )
            _pin_hnsw_threads(raw)
            _collection_cache = ChromaCollection(raw)
            _record_palace_db_identity()
            _metadata_cache = None
            _metadata_cache_time = 0
        elif _collection_cache is None:
            ef_kwargs = {}
            if with_embedding:
                ef = ChromaBackend._resolve_embedding_function()
                ef_kwargs = {"embedding_function": ef} if ef is not None else {}
            raw = client.get_collection(_config.collection_name, **ef_kwargs)
            _collection_cache = ChromaCollection(raw)
            _record_palace_db_identity()
            _metadata_cache = None
            _metadata_cache_time = 0
        return _collection_cache
    except Exception:
        return None


def _no_palace():
    return {
        "error": "No palace found",
        "hint": "Run: mempalace init <dir> && mempalace mine <dir>",
    }


# ==================== HELPERS ====================


def _fetch_all_metadata(col, where=None):
    """Paginate col.get() to avoid the 10K silent truncation limit."""
    total = col.count()
    all_meta = []
    offset = 0
    while offset < total:
        kwargs = {"include": ["metadatas"], "limit": 1000, "offset": offset}
        if where:
            kwargs["where"] = where
        batch = col.get(**kwargs)
        if not batch["metadatas"]:
            break
        all_meta.extend(batch["metadatas"])
        offset += len(batch["metadatas"])
    return all_meta


_metadata_cache = None
_metadata_cache_time = 0
_METADATA_CACHE_TTL = 5.0  # seconds
_MAX_RESULTS = 100  # upper bound for search/list limit params


def _get_cached_metadata(col, where=None):
    """Return cached metadata if fresh, else fetch and cache."""
    global _metadata_cache, _metadata_cache_time
    now = time.time()
    if (
        where is None
        and _metadata_cache is not None
        and (now - _metadata_cache_time) < _METADATA_CACHE_TTL
    ):
        return _metadata_cache
    result = _fetch_all_metadata(col, where=where)
    if where is None:
        _metadata_cache = result
        _metadata_cache_time = now
    return result


def _sanitize_optional_name(value: str = None, field_name: str = "name") -> str:
    """Validate optional wing/room-style filters."""
    if value is None or not value.strip():
        return None
    return sanitize_name(value, field_name)


# ==================== READ TOOLS ====================


def _tool_status_via_sqlite() -> dict:
    """Pure-sqlite status reader for the #1222 fallback path.

    When the HNSW capacity probe detects divergence, opening the chromadb
    persistent client can segfault. This reader pulls the same wing/room
    breakdown directly from ``embedding_metadata`` so the operator still
    gets a working status response — and crucially the
    ``vector_disabled`` flag — without us touching the vector segment.
    """
    import sqlite3 as _sqlite3

    db_path = os.path.join(_config.palace_path, "chroma.sqlite3")
    if not os.path.isfile(db_path):
        return _no_palace()

    wings: dict = {}
    rooms: dict = {}
    total = 0
    try:
        conn = _sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                """
                SELECT COUNT(*)
                FROM embeddings e
                JOIN segments s ON e.segment_id = s.id
                JOIN collections c ON s.collection = c.id
                WHERE c.name = 'mempalace_drawers'
                """
            ).fetchone()
            total = int(row[0]) if row and row[0] is not None else 0
            for key, target in (("wing", wings), ("room", rooms)):
                for value, count in conn.execute(
                    """
                    SELECT em.string_value, COUNT(*)
                    FROM embedding_metadata em
                    JOIN embeddings e ON em.id = e.id
                    JOIN segments s ON e.segment_id = s.id
                    JOIN collections c ON s.collection = c.id
                    WHERE c.name = 'mempalace_drawers'
                      AND em.key = ?
                      AND em.string_value IS NOT NULL
                    GROUP BY em.string_value
                    """,
                    (key,),
                ):
                    target[value] = count
        finally:
            conn.close()
    except _sqlite3.Error:
        logger.exception("tool_status sqlite fallback read failed")

    result = {
        "total_drawers": total,
        "wings": wings,
        "rooms": rooms,
        "protocol": PALACE_PROTOCOL,
        "aaak_dialect": AAAK_SPEC,
        "vector_disabled": _vector_disabled,
    }
    if _vector_disabled_reason:
        result["vector_disabled_reason"] = _vector_disabled_reason
    if _vector_disabled_code:
        result["vector_disabled_code"] = _vector_disabled_code
        result["vector_disabled_since"] = _vector_state_changed_at
    result["vector_state_transitions"] = _vector_state_transitions
    if _vector_capacity_status:
        result["hnsw_capacity"] = {
            "sqlite_count": _vector_capacity_status.get("sqlite_count"),
            "hnsw_count": _vector_capacity_status.get("hnsw_count"),
            "divergence": _vector_capacity_status.get("divergence"),
            "probe_wait_ms": _vector_capacity_status.get("probe_wait_ms"),
            "evidence_stale": _vector_capacity_status.get("evidence_stale", False),
            "evidence_age_seconds": _vector_capacity_status.get("evidence_age_seconds"),
        }
    return result


def tool_status():
    # Run the safe sqlite/pickle probe before we touch chromadb. In the
    # #1222 failure mode, opening the persistent client to call .count()
    # can segfault — short-circuit to a pure-sqlite path when divergence
    # is detected so status stays reachable.
    db_exists = os.path.isfile(os.path.join(_config.palace_path, "chroma.sqlite3"))
    _refresh_vector_disabled_flag()

    if _vector_disabled:
        return _tool_status_via_sqlite()

    # Status is a read. A materialized SQLite file does not authorize creating
    # a collection or modifying HNSW configuration (#22). A cold-start DB with
    # no drawer collection is read through SQLite and still reports zero (#830).
    col = _get_collection(create=False, with_embedding=False)
    if not col:
        if db_exists:
            return _tool_status_via_sqlite()
        return _no_palace()
    count = col.count()
    wings = {}
    rooms = {}
    result = {
        "total_drawers": count,
        "wings": wings,
        "rooms": rooms,
        "protocol": PALACE_PROTOCOL,
        "aaak_dialect": AAAK_SPEC,
    }
    try:
        if count > 10000:
            logger.info(
                f"Palace too large ({count} drawers) for full status scan. Returning count only."
            )
            result["note"] = "Palace too large for real-time wing/room breakdown."
        else:
            all_meta = _get_cached_metadata(col)
            for m in all_meta:
                m = m or {}
                w = m.get("wing", "unknown")
                r = m.get("room", "unknown")
                wings[w] = wings.get(w, 0) + 1
                rooms[r] = rooms.get(r, 0) + 1
    except Exception as e:
        logger.exception("tool_status metadata fetch failed")
        result["error"] = str(e)
        result["partial"] = True
    return result


# ── AAAK Dialect Spec ─────────────────────────────────────────────────────────
# Included in status response so the AI learns it on first wake-up call.
# Also available via mempalace_get_aaak_spec tool.

PALACE_PROTOCOL = """IMPORTANT — MemPalace Memory Protocol:
1. ON WAKE-UP: Call mempalace_status to load palace overview + AAAK spec.
2. BEFORE RESPONDING about any person, project, or past event: call mempalace_kg_query or mempalace_search FIRST. Never guess — verify.
3. IF UNSURE about a fact (name, gender, age, relationship): say "let me check" and query the palace. Wrong is worse than slow.
4. AFTER EACH SESSION: call mempalace_diary_write to record what happened, what you learned, what matters.
5. WHEN FACTS CHANGE: call mempalace_kg_invalidate on the old fact, mempalace_kg_add for the new one.

This protocol ensures the AI KNOWS before it speaks. Storage is not memory — but storage + this protocol = memory."""

AAAK_SPEC = """AAAK is a compressed memory dialect that MemPalace uses for efficient storage.
It is designed to be readable by both humans and LLMs without decoding.

FORMAT:
  ENTITIES: 3-letter uppercase codes. ALC=Alice, JOR=Jordan, RIL=Riley, MAX=Max, BEN=Ben.
  EMOTIONS: *action markers* before/during text. *warm*=joy, *fierce*=determined, *raw*=vulnerable, *bloom*=tenderness.
  STRUCTURE: Pipe-separated fields. FAM: family | PROJ: projects | ⚠: warnings/reminders.
  DATES: ISO format (2026-03-31). COUNTS: Nx = N mentions (e.g., 570x).
  IMPORTANCE: ★ to ★★★★★ (1-5 scale).
  HALLS: hall_facts, hall_events, hall_discoveries, hall_preferences, hall_advice.
  WINGS: wing_user, wing_agent, wing_team, wing_code, wing_myproject, wing_hardware, wing_ue5, wing_ai_research.
  ROOMS: Hyphenated slugs representing named ideas (e.g., chromadb-setup, gpu-pricing).

EXAMPLE:
  FAM: ALC→♡JOR | 2D(kids): RIL(18,sports) MAX(11,chess+swimming) | BEN(contributor)

Read AAAK naturally — expand codes mentally, treat *markers* as emotional context.
When WRITING AAAK: use entity codes, mark emotions, keep structure tight."""


def tool_list_wings():
    col = _get_collection()
    if not col:
        return _no_palace()
    wings = {}
    result = {"wings": wings}
    try:
        all_meta = _get_cached_metadata(col)
        for m in all_meta:
            m = m or {}
            w = m.get("wing", "unknown")
            wings[w] = wings.get(w, 0) + 1
    except Exception as e:
        logger.exception("tool_list_wings metadata fetch failed")
        result["error"] = str(e)
        result["partial"] = True
    return result


def tool_list_rooms(wing: str = None):
    try:
        wing = _sanitize_optional_name(wing, "wing")
    except ValueError as e:
        return {"error": str(e)}
    col = _get_collection()
    if not col:
        return _no_palace()
    rooms = {}
    result = {"wing": wing or "all", "rooms": rooms}
    try:
        where = {"wing": wing} if wing else None
        all_meta = _fetch_all_metadata(col, where=where)
        for m in all_meta:
            m = m or {}
            r = m.get("room", "unknown")
            rooms[r] = rooms.get(r, 0) + 1
    except Exception as e:
        logger.exception("tool_list_rooms metadata fetch failed")
        result["error"] = str(e)
        result["partial"] = True
    return result


def tool_get_taxonomy():
    col = _get_collection()
    if not col:
        return _no_palace()
    taxonomy = {}
    result = {"taxonomy": taxonomy}
    try:
        all_meta = _get_cached_metadata(col)
        for m in all_meta:
            m = m or {}
            w = m.get("wing", "unknown")
            r = m.get("room", "unknown")
            if w not in taxonomy:
                taxonomy[w] = {}
            taxonomy[w][r] = taxonomy[w].get(r, 0) + 1
    except Exception as e:
        logger.exception("tool_get_taxonomy metadata fetch failed")
        result["error"] = str(e)
        result["partial"] = True
    return result


def tool_search(
    query: str,
    limit: int = 5,
    wing: str = None,
    room: str = None,
    max_distance: float = 1.5,
    min_similarity: float = None,
    context: str = None,
):
    limit = max(1, min(limit, _MAX_RESULTS))
    try:
        wing = _sanitize_optional_name(wing, "wing")
        room = _sanitize_optional_name(room, "room")
    except ValueError as e:
        return {"error": str(e)}
    # Backwards compat: accept old name
    # Backwards compat: convert old similarity scale (higher=stricter) to
    # distance scale (lower=stricter). Similarity 0.8 → distance 0.2.
    dist = (1.0 - min_similarity) if min_similarity is not None else max_distance
    # Mitigate system prompt contamination (Issue #333)
    sanitized = sanitize_query(query)
    # Ensure the vector-disabled probe has been run via the safe
    # sqlite/pickle path before we touch chromadb. Calling _get_client()
    # here would defeat the fallback — it constructs a PersistentClient
    # which can segfault on segment load in the #1222 failure mode.
    _refresh_vector_disabled_flag()
    result = search_memories(
        sanitized["clean_query"],
        palace_path=_config.palace_path,
        wing=wing,
        room=room,
        n_results=limit,
        max_distance=dist,
        vector_disabled=_vector_disabled,
        vector_disabled_code=_vector_disabled_code if _vector_disabled else "",
        vector_disabled_since=_vector_state_changed_at if _vector_disabled else "",
    )
    if _vector_disabled:
        result["vector_disabled"] = True
        result["vector_disabled_reason"] = _vector_disabled_reason
        result["vector_disabled_code"] = _vector_disabled_code
        result["vector_disabled_since"] = _vector_state_changed_at
    # Attach sanitizer metadata for transparency
    if sanitized["was_sanitized"]:
        result["query_sanitized"] = True
        result["sanitizer"] = {
            "method": sanitized["method"],
            "original_length": sanitized["original_length"],
            "clean_length": sanitized["clean_length"],
            "clean_query": sanitized["clean_query"],
        }
    if context:
        result["context_received"] = True
    return result


def tool_check_duplicate(content: str, threshold: float = 0.9):
    _refresh_vector_disabled_flag()
    if _vector_disabled:
        # Without a usable HNSW we can't compute cosine similarity for
        # near-duplicate detection. Report the limitation rather than
        # silently returning "not a duplicate" — false negatives here
        # would let the AI re-file content the palace already holds.
        return {
            "is_duplicate": False,
            "matches": [],
            "vector_disabled": True,
            "vector_disabled_reason": _vector_disabled_reason,
            "vector_disabled_code": _vector_disabled_code,
            "vector_disabled_since": _vector_state_changed_at,
            "hint": (
                "duplicate detection requires vector search; run `mempalace repair` to restore"
            ),
        }
    col = _get_collection()
    if not col:
        return _no_palace()
    try:
        results = col.query(
            query_texts=[content],
            n_results=5,
            include=["metadatas", "documents", "distances"],
        )
        duplicates = []
        if results["ids"] and results["ids"][0]:
            for i, drawer_id in enumerate(results["ids"][0]):
                dist = results["distances"][0][i]
                similarity = round(1 - dist, 3)
                if similarity >= threshold:
                    meta = results["metadatas"][0][i]
                    doc = results["documents"][0][i]
                    duplicates.append(
                        {
                            "id": drawer_id,
                            "wing": meta.get("wing", "?"),
                            "room": meta.get("room", "?"),
                            "similarity": similarity,
                            "content": doc[:200] + "..." if len(doc) > 200 else doc,
                        }
                    )
        return {
            "is_duplicate": len(duplicates) > 0,
            "matches": duplicates,
        }
    except Exception:
        logger.exception("check_duplicate failed")
        return {"error": "Duplicate check failed"}


def tool_get_aaak_spec():
    """Return the AAAK dialect specification."""
    return {"aaak_spec": AAAK_SPEC}


def tool_traverse_graph(start_room: str, max_hops: int = 2):
    """Walk the palace graph from a room. Find connected ideas across wings."""
    max_hops = max(1, min(max_hops, 10))
    col = _get_collection()
    if not col:
        return _no_palace()
    return traverse(start_room, col=col, max_hops=max_hops)


def tool_find_tunnels(wing_a: str = None, wing_b: str = None):
    """Find rooms that bridge two wings — the hallways connecting domains."""
    try:
        wing_a = _sanitize_optional_name(wing_a, "wing_a")
        wing_b = _sanitize_optional_name(wing_b, "wing_b")
    except ValueError as e:
        return {"error": str(e)}
    col = _get_collection()
    if not col:
        return _no_palace()
    return find_tunnels(wing_a, wing_b, col=col)


def tool_graph_stats():
    """Palace graph overview: nodes, tunnels, edges, connectivity."""
    col = _get_collection()
    if not col:
        return _no_palace()
    return graph_stats(col=col)


def tool_create_tunnel(
    source_wing: str,
    source_room: str,
    target_wing: str,
    target_room: str,
    label: str = "",
    source_drawer_id: str = None,
    target_drawer_id: str = None,
):
    """Create an explicit cross-wing tunnel between two palace locations.

    Use when you notice content in one project relates to another project.
    Example: an API design discussion in project_api connects to the
    database schema in project_database.
    """
    try:
        source_wing = sanitize_name(source_wing, "source_wing")
        source_room = sanitize_name(source_room, "source_room")
        target_wing = sanitize_name(target_wing, "target_wing")
        target_room = sanitize_name(target_room, "target_room")
    except ValueError as e:
        return {"error": str(e)}
    return create_tunnel(
        source_wing,
        source_room,
        target_wing,
        target_room,
        label=label,
        source_drawer_id=source_drawer_id,
        target_drawer_id=target_drawer_id,
    )


def tool_list_tunnels(wing: str = None):
    """List all explicit cross-wing tunnels, optionally filtered by wing."""
    try:
        wing = _sanitize_optional_name(wing, "wing")
    except ValueError as e:
        return {"error": str(e)}
    return list_tunnels(wing)


def tool_delete_tunnel(tunnel_id: str):
    """Delete an explicit tunnel by its ID."""
    if not tunnel_id or not isinstance(tunnel_id, str):
        return {"error": "tunnel_id is required"}
    return delete_tunnel(tunnel_id)


def tool_follow_tunnels(wing: str, room: str):
    """Follow explicit tunnels from a room to see connected drawers in other wings."""
    try:
        wing = sanitize_name(wing, "wing")
        room = sanitize_name(room, "room")
    except ValueError as e:
        return {"error": str(e)}
    col = _get_collection()
    return follow_tunnels(wing, room, col=col)


# ==================== WRITE TOOLS ====================


def _serialized_palace_mutation(handler):
    """Coordinate MCP mutations with managed receipt writers for this palace."""
    if getattr(handler, "_mempalace_serialized_mutation", False):
        return handler

    @wraps(handler)
    def guarded(*args, **kwargs):
        try:
            with managed_write_scope(_config.palace_path, lock_factory=mine_palace_lock):
                return handler(*args, **kwargs)
        except MineAlreadyRunning as exc:
            return {
                "success": False,
                "busy": True,
                "error": str(exc),
            }

    guarded._mempalace_serialized_mutation = True
    return guarded


def _managed_mcp_mutations(col) -> ManagedMcpMutationService:
    """Return the private receipt-aware writer used by every MCP row mutation."""
    closet_collection = None
    with _collection_cache_lock:
        try:
            raw_closets = _get_client().get_collection("mempalace_closets")
            closet_collection = ChromaCollection(raw_closets)
        except (_ChromaNotFoundError, _ChromaInvalidCollectionError):
            pass
    return ManagedMcpMutationService(
        palace_path=_config.palace_path,
        drawer_collection=col,
        closet_collection=closet_collection,
        knowledge_graph=_kg,
        caller="mcp",
    )


def _source_name_hint(source_file: str = None) -> str:
    """Retain a useful source label without persisting an absolute path."""
    if not source_file:
        return ""
    value = str(source_file).strip()
    if not value:
        return ""
    return (Path(value).name or value)[:512]


@_serialized_palace_mutation
def tool_add_drawer(
    wing: str,
    room: str,
    content: str,
    source_file: str = None,
    added_by: str = "mcp",
    source_id: str = None,
):
    """File one logical source into a receipt-owned drawer."""
    global _metadata_cache
    try:
        wing = sanitize_name(wing, "wing")
        room = sanitize_name(room, "room")
        content = sanitize_content(content)
        source_id = validate_source_id(source_id)
        added_by = sanitize_name(added_by, "added_by")
    except ValueError as e:
        return {"success": False, "error": str(e)}

    col = _get_collection(create=True)
    if not col:
        return _no_palace()
    try:
        service = _managed_mcp_mutations(col)
        drawer_id = service.drawer_id_for(source_id)
        source_name = _source_name_hint(source_file)
        filed_at = datetime.now().isoformat()
        _wal_log(
            "add_drawer",
            {
                "drawer_id": drawer_id,
                "wing": wing,
                "room": room,
                "added_by": added_by,
                "content_length": len(content),
                "content_preview": content[:200],
            },
        )
        metadata = {
            "wing": wing,
            "room": room,
            "chunk_index": 0,
            "added_by": added_by,
            "filed_at": filed_at,
        }
        if source_name:
            metadata["source_name"] = source_name
        result = service.write_drawer(
            source_id=source_id,
            drawer_id=drawer_id,
            content=content,
            metadata=metadata,
        )
        _metadata_cache = None
        logger.info(f"Filed drawer: {drawer_id} → {wing}/{room}")
        return {
            "success": True,
            "reason": "already_exists" if result.unchanged else "written",
            "drawer_id": drawer_id,
            "source_id": source_id,
            "receipt_id": result.receipt_id,
            "wing": wing,
            "room": room,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


@_serialized_palace_mutation
def tool_delete_drawer(drawer_id: str, source_id: str = None):
    """Delete one receipt-owned drawer and publish a zero-output successor."""
    global _metadata_cache
    try:
        source_id = validate_source_id(source_id)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    col = _get_collection()
    if not col:
        return _no_palace()

    try:
        service = _managed_mcp_mutations(col)
        _wal_log(
            "delete_drawer",
            {
                "drawer_id": drawer_id,
            },
        )
        result = service.delete_drawer(source_id=source_id, drawer_id=drawer_id)
        _metadata_cache = None
        logger.info(f"Deleted drawer: {drawer_id}")
        return {
            "success": True,
            "reason": "already_deleted" if result.unchanged else "deleted",
            "drawer_id": drawer_id,
            "source_id": source_id,
            "receipt_id": result.receipt_id,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


def tool_get_drawer(drawer_id: str):
    """Fetch a single drawer by ID. Returns full content and metadata."""
    col = _get_collection()
    if not col:
        return _no_palace()
    try:
        result = col.get(ids=[drawer_id], include=["documents", "metadatas"])
        if not result["ids"]:
            return {"error": f"Drawer not found: {drawer_id}"}
        meta = result["metadatas"][0]
        doc = result["documents"][0]
        # source_file is the absolute filesystem path written by the
        # miners. Reduce to its basename before handing it to the MCP
        # client — same threat model as the palace_path leak fix:
        # nested-agent / multi-server topologies treat the client as a
        # separate trust domain. Basename preserves citation utility.
        # Mirrors the searcher.search_memories() return shape.
        safe_meta = dict(meta) if meta else {}
        if safe_meta.get("source_file"):
            safe_meta["source_file"] = Path(safe_meta["source_file"]).name
        return {
            "drawer_id": drawer_id,
            "content": doc,
            "wing": safe_meta.get("wing", ""),
            "room": safe_meta.get("room", ""),
            "metadata": safe_meta,
        }
    except Exception as e:
        return {"error": str(e)}


def tool_list_drawers(wing: str = None, room: str = None, limit: int = 20, offset: int = 0):
    """List drawers with pagination. Optional wing/room filter."""
    limit = max(1, min(limit, _MAX_RESULTS))
    offset = max(0, offset)
    try:
        wing = _sanitize_optional_name(wing, "wing")
        room = _sanitize_optional_name(room, "room")
    except ValueError as e:
        return {"error": str(e)}
    col = _get_collection()
    if not col:
        return _no_palace()
    try:
        where = None
        conditions = []
        if wing:
            conditions.append({"wing": wing})
        if room:
            conditions.append({"room": room})
        if len(conditions) == 1:
            where = conditions[0]
        elif len(conditions) > 1:
            where = {"$and": conditions}

        kwargs = {"include": ["documents", "metadatas"], "limit": limit, "offset": offset}
        if where:
            kwargs["where"] = where
        result = col.get(**kwargs)

        drawers = []
        for i, did in enumerate(result["ids"]):
            meta = result["metadatas"][i]
            doc = result["documents"][i]
            drawers.append(
                {
                    "drawer_id": did,
                    "wing": meta.get("wing", ""),
                    "room": meta.get("room", ""),
                    "content_preview": doc[:200] + "..." if len(doc) > 200 else doc,
                }
            )
        return {
            "drawers": drawers,
            "count": len(drawers),
            "offset": offset,
            "limit": limit,
        }
    except Exception as e:
        return {"error": str(e)}


@_serialized_palace_mutation
def tool_update_drawer(
    drawer_id: str,
    content: str = None,
    wing: str = None,
    room: str = None,
    source_id: str = None,
):
    """Supersede one receipt-owned drawer's content and/or metadata."""
    global _metadata_cache

    if content is None and wing is None and room is None:
        return {"success": True, "drawer_id": drawer_id, "noop": True}

    try:
        source_id = validate_source_id(source_id)
    except ValueError as e:
        return {"success": False, "error": str(e)}

    col = _get_collection()
    if not col:
        return _no_palace()
    try:
        service = _managed_mcp_mutations(col)
        old_doc, old_meta, old_embedding = service.require_owned_drawer(
            source_id=source_id,
            drawer_id=drawer_id,
        )

        new_doc = old_doc
        if content is not None:
            try:
                new_doc = sanitize_content(content)
            except ValueError as e:
                return {"success": False, "error": str(e)}

        new_meta = {
            key: value
            for key, value in old_meta.items()
            if not key.startswith("write_") and key != "source_file"
        }
        if wing is not None:
            try:
                new_meta["wing"] = sanitize_name(wing, "wing")
            except ValueError as e:
                return {"success": False, "error": str(e)}
        if room is not None:
            try:
                new_meta["room"] = sanitize_name(room, "room")
            except ValueError as e:
                return {"success": False, "error": str(e)}

        _wal_log(
            "update_drawer",
            {
                "drawer_id": drawer_id,
                "old_wing": old_meta.get("wing", ""),
                "old_room": old_meta.get("room", ""),
                "new_wing": new_meta.get("wing", ""),
                "new_room": new_meta.get("room", ""),
                "content_changed": content is not None,
                "content_preview": new_doc[:200] if content is not None else None,
            },
        )

        new_meta["updated_at"] = datetime.now().isoformat()
        result = service.write_drawer(
            source_id=source_id,
            drawer_id=drawer_id,
            content=new_doc,
            metadata=new_meta,
            embedding=old_embedding if new_doc == old_doc else None,
        )

        _metadata_cache = None

        logger.info(f"Updated drawer: {drawer_id}")
        return {
            "success": True,
            "drawer_id": drawer_id,
            "source_id": source_id,
            "receipt_id": result.receipt_id,
            "reason": "unchanged" if result.unchanged else "updated",
            "wing": new_meta.get("wing", ""),
            "room": new_meta.get("room", ""),
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


# ==================== KNOWLEDGE GRAPH ====================


def tool_kg_query(entity: str, as_of: str = None, direction: str = "both"):
    """Query the knowledge graph for an entity's relationships."""
    try:
        entity = sanitize_kg_value(entity, "entity")
    except ValueError as e:
        return {"error": str(e)}
    if direction not in ("outgoing", "incoming", "both"):
        return {"error": "direction must be 'outgoing', 'incoming', or 'both'"}
    results = _kg.query_entity(entity, as_of=as_of, direction=direction)
    return {"entity": entity, "as_of": as_of, "facts": results, "count": len(results)}


def tool_kg_add(
    subject: str,
    predicate: str,
    object: str,
    valid_from: str = None,
    valid_to: str = None,
    source_closet: str = None,
    source_file: str = None,
    source_drawer_id: str = None,
):
    """Add a relationship to the knowledge graph.

    All temporal and provenance fields are optional. ``valid_to`` lets callers
    backfill historical facts with a known end date in a single call (instead
    of a separate ``kg_invalidate``). ``source_file`` and ``source_drawer_id``
    are RFC 002 provenance fields populated by adapters / bulk importers.

    TODO(#1283): once the ISO-8601 validation PR lands, wire ``validate_iso_date``
    over ``valid_from`` / ``valid_to`` here so malformed dates fail fast at the
    MCP boundary instead of silently producing empty query results.
    """
    try:
        subject = sanitize_kg_value(subject, "subject")
        predicate = sanitize_name(predicate, "predicate")
        object = sanitize_kg_value(object, "object")
    except ValueError as e:
        return {"success": False, "error": str(e)}

    _wal_log(
        "kg_add",
        {
            "subject": subject,
            "predicate": predicate,
            "object": object,
            "valid_from": valid_from,
            "valid_to": valid_to,
            "source_closet": source_closet,
            "source_file": source_file,
            "source_drawer_id": source_drawer_id,
        },
    )
    triple_id = _kg.add_triple(
        subject,
        predicate,
        object,
        valid_from=valid_from,
        valid_to=valid_to,
        source_closet=source_closet,
        source_file=source_file,
        source_drawer_id=source_drawer_id,
    )
    return {"success": True, "triple_id": triple_id, "fact": f"{subject} → {predicate} → {object}"}


def tool_kg_invalidate(subject: str, predicate: str, object: str, ended: str = None):
    """Mark a fact as no longer true (set end date).

    Returns the actual ``ended`` date that was stored — when the caller omits
    ``ended``, the underlying graph stamps ``date.today()``, and the response
    reflects that resolved value (instead of the literal string ``"today"``)
    so callers can verify what was persisted.

    TODO(#1283): apply ``validate_iso_date`` to ``ended`` once that PR lands.
    """
    try:
        subject = sanitize_kg_value(subject, "subject")
        predicate = sanitize_name(predicate, "predicate")
        object = sanitize_kg_value(object, "object")
    except ValueError as e:
        return {"success": False, "error": str(e)}
    resolved_ended = ended or date.today().isoformat()
    _wal_log(
        "kg_invalidate",
        {
            "subject": subject,
            "predicate": predicate,
            "object": object,
            "ended": resolved_ended,
        },
    )
    _kg.invalidate(subject, predicate, object, ended=resolved_ended)
    return {
        "success": True,
        "fact": f"{subject} → {predicate} → {object}",
        "ended": resolved_ended,
    }


def tool_kg_timeline(entity: str = None):
    """Get chronological timeline of facts, optionally for one entity."""
    if entity is not None:
        try:
            entity = sanitize_kg_value(entity, "entity")
        except ValueError as e:
            return {"error": str(e)}
    results = _kg.timeline(entity)
    return {"entity": entity or "all", "timeline": results, "count": len(results)}


def tool_kg_stats():
    """Knowledge graph overview: entities, triples, relationship types."""
    return _kg.stats()


# ==================== AGENT DIARY ====================


def tool_diary_write(
    agent_name: str,
    entry: str,
    topic: str = "general",
    wing: str = "",
    source_id: str = "",
):
    """
    Write a diary entry for this agent. Entries are timestamped and
    accumulate over time in a diary room.

    This is the agent's personal journal — observations, thoughts,
    what it worked on, what it noticed, what it thinks matters.

    Note: ``agent_name`` is normalized to lowercase before storage so
    that diary reads are case-insensitive (see #1243). "Claude",
    "claude", and "CLAUDE" all resolve to the same agent.
    """
    try:
        agent_name = sanitize_name(agent_name, "agent_name").lower()
        entry = sanitize_content(entry)
        topic = sanitize_name(topic, "topic")
    except ValueError as e:
        return {"success": False, "error": str(e)}

    if wing:
        wing = sanitize_name(wing)
    else:
        wing = f"wing_{agent_name.replace(' ', '_')}"
    room = "diary"
    col = _get_collection(create=True)
    if not col:
        return _no_palace()

    try:
        now = datetime.now()
        if source_id:
            source_id = validate_source_id(source_id)
        else:
            source_id = (
                f"auto:{now.strftime('%Y%m%d_%H%M%S%f')}:"
                f"{hashlib.sha256(entry.encode()).hexdigest()[:12]}"
            )
        service = _managed_mcp_mutations(col)
        entry_id = service.diary_entry_id_for(
            source_id=source_id,
            agent=agent_name,
            wing=wing,
        )
        _wal_log(
            "diary_write",
            {
                "agent_name": agent_name,
                "topic": topic,
                "entry_id": entry_id,
                "entry_preview": entry[:200],
            },
        )
        # TODO: Future versions should expand AAAK before embedding to improve
        # semantic search quality. For now, store raw AAAK in metadata so it's
        # preserved, and keep the document as-is for embedding (even though
        # compressed AAAK degrades embedding quality).
        metadata = {
            "wing": wing,
            "room": room,
            "hall": "hall_diary",
            "topic": topic,
            "type": "diary_entry",
            "agent": agent_name,
            "filed_at": now.isoformat(),
            "date": now.strftime("%Y-%m-%d"),
        }
        result = service.write_diary_entry(
            source_id=source_id,
            agent=agent_name,
            wing=wing,
            entry_id=entry_id,
            entry=entry,
            metadata=metadata,
        )
        readback = _collection_rows_for_ids(col, [entry_id])
        stored_timestamp = readback[entry_id][1].get("filed_at", now.isoformat())
        logger.info(f"Diary entry: {entry_id} → {wing}/diary/{topic}")
        return {
            "success": True,
            "reason": "already_exists" if result.unchanged else "written",
            "entry_id": entry_id,
            "source_id": source_id,
            "receipt_id": result.receipt_id,
            "agent": agent_name,
            "topic": topic,
            "timestamp": stored_timestamp,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


def tool_diary_read(agent_name: str, last_n: int = 10, wing: str = ""):
    """
    Read an agent's recent diary entries. Returns the last N entries
    in chronological order — the agent's personal journal.

    When ``wing`` is provided, reads only from that wing. When ``wing``
    is empty or omitted, returns entries from every wing this agent has
    written to. Diary writes from hooks land in project-derived wings
    (``wing_<project>``), so requiring a specific wing on read would
    silo those entries from agent-initiated reads.

    Note: ``agent_name`` is normalized to lowercase before filtering so
    that reads are case-insensitive (see #1243). Entries written under
    pre-fix mixed-case agent names will not match the lowercase filter;
    use ``mempalace repair`` to migrate legacy data if needed.
    """
    try:
        agent_name = sanitize_name(agent_name, "agent_name").lower()
        if wing:
            wing = sanitize_name(wing)
    except ValueError as e:
        return {"error": str(e)}
    last_n = max(1, min(last_n, 100))
    col = _get_collection()
    if not col:
        return _no_palace()

    # Build filter: always scope by agent + room=diary. Wing is optional —
    # when empty, return entries across all wings for this agent (matches
    # the #1097 empty-string-as-no-filter convention for LLM ergonomics).
    conditions = [{"room": "diary"}, {"agent": agent_name}]
    if wing:
        conditions.insert(0, {"wing": wing})

    try:
        results = col.get(
            where={"$and": conditions},
            include=["documents", "metadatas"],
            limit=10000,
        )

        if not results["ids"]:
            return {"agent": agent_name, "entries": [], "message": "No diary entries yet."}

        # Combine and sort by timestamp
        entries = []
        for doc, meta in zip(results["documents"], results["metadatas"]):
            entries.append(
                {
                    "date": meta.get("date", ""),
                    "timestamp": meta.get("filed_at", ""),
                    "topic": meta.get("topic", ""),
                    "content": doc,
                }
            )

        entries.sort(key=lambda x: x["timestamp"], reverse=True)
        entries = entries[:last_n]

        return {
            "agent": agent_name,
            "entries": entries,
            "total": len(results["ids"]),
            "showing": len(entries),
        }
    except Exception:
        logger.exception("diary_read failed")
        return {"error": "Failed to read diary entries"}


def tool_hook_settings(silent_save: bool = None, desktop_toast: bool = None):
    """
    Get or set hook behavior settings.

    - silent_save: True = stop hook saves directly (no MCP clutter),
      False = legacy blocking MCP calls. Default: True.
    - desktop_toast: True = show notify-send desktop toast on save,
      False = terminal-only notification. Default: False.

    Call with no arguments to see current settings.
    """
    from .config import MempalaceConfig

    try:
        config = MempalaceConfig()
    except Exception as e:
        return {"success": False, "error": str(e)}

    changed = []
    if silent_save is not None:
        config.set_hook_setting("silent_save", silent_save)
        changed.append(f"silent_save → {silent_save}")
    if desktop_toast is not None:
        config.set_hook_setting("desktop_toast", desktop_toast)
        changed.append(f"desktop_toast → {desktop_toast}")

    # Re-read to return current state
    try:
        config = MempalaceConfig()
    except Exception:
        pass

    result = {
        "success": True,
        "settings": {
            "silent_save": config.hook_silent_save,
            "desktop_toast": config.hook_desktop_toast,
        },
    }
    if changed:
        result["updated"] = changed
    return result


def tool_memories_filed_away():
    """Acknowledge the latest silent checkpoint. Returns a short summary."""
    state_dir = Path.home() / ".mempalace" / "hook_state"
    ack_file = state_dir / "last_checkpoint"
    if not ack_file.is_file():
        return {
            "status": "quiet",
            "message": "No recent journal entry",
            "count": 0,
            "timestamp": None,
        }
    try:
        data = json.loads(ack_file.read_text(encoding="utf-8"))
        ack_file.unlink(missing_ok=True)
        msgs = data.get("msgs", 0)
        return {
            "status": "ok",
            "message": f"\u2726 {msgs} messages tucked into drawers",
            "count": msgs,
            "timestamp": data.get("ts", None),
        }
    except (json.JSONDecodeError, OSError):
        ack_file.unlink(missing_ok=True)
        return {
            "status": "error",
            "message": "\u2726 Journal entry filed in the palace",
            "count": 0,
            "timestamp": None,
        }


# ==================== SETTINGS TOOLS ====================


def tool_reconnect():
    """Force the MCP server to drop the cached ChromaDB collection and reconnect.

    Use after external scripts or CLI commands modify the palace database
    directly, which can leave the in-memory HNSW index stale.
    """
    global \
        _client_cache, \
        _superseded_client, \
        _collection_cache, \
        _palace_db_inode, \
        _palace_db_mtime, \
        _vector_disabled, \
        _vector_disabled_reason, \
        _vector_disabled_code
    with _collection_cache_lock:
        # Give the cached client's reference back before reconnecting: dropping the
        # pointer alone keeps the old system referenced, and a replacement directory at
        # the same path is then refused for the rest of the process.
        released, _client_cache = _client_cache, None
        _collection_cache = None
        _palace_db_inode = 0
        _palace_db_mtime = 0.0
        ChromaBackend._release_superseded_client(released)
        pending, _superseded_client = _superseded_client, None
        ChromaBackend._release_superseded_client(pending)
    # Force probe re-run on next _get_client by clearing the flag now;
    # _refresh_vector_disabled_flag will re-set it if the divergence
    # still applies after the reconnect.
    _vector_disabled = False
    _vector_disabled_reason = ""
    _vector_disabled_code = ""
    _invalidate_hnsw_capacity_probe_cache()
    try:
        col = _get_collection()
        if col is None:
            return {
                "success": False,
                "message": "No palace found after reconnect",
                "drawers": 0,
                "vector_disabled": _vector_disabled,
            }
        return {
            "success": True,
            "message": "Reconnected to palace",
            "drawers": col.count(),
            "vector_disabled": _vector_disabled,
            "vector_disabled_reason": _vector_disabled_reason,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


# ==================== MCP PROTOCOL ====================

# Durable MCP palace mutations share the same exclusive process/cross-process
# boundary as managed source rewrites. Chroma still does not provide a backend
# transaction across read predicates and mutation, so exact row rechecks above
# remain mandatory inside this strongest process-local boundary.
tool_create_tunnel = _serialized_palace_mutation(tool_create_tunnel)
tool_delete_tunnel = _serialized_palace_mutation(tool_delete_tunnel)
tool_kg_add = _serialized_palace_mutation(tool_kg_add)
tool_kg_invalidate = _serialized_palace_mutation(tool_kg_invalidate)
tool_diary_write = _serialized_palace_mutation(tool_diary_write)
tool_reconnect = _serialized_palace_mutation(tool_reconnect)

TOOLS = {
    "mempalace_status": {
        "description": "Palace overview — total drawers, wing and room counts",
        "input_schema": {"type": "object", "properties": {}},
        "handler": tool_status,
    },
    "mempalace_list_wings": {
        "description": "List all wings with drawer counts",
        "input_schema": {"type": "object", "properties": {}},
        "handler": tool_list_wings,
    },
    "mempalace_list_rooms": {
        "description": "List rooms within a wing (or all rooms if no wing given)",
        "input_schema": {
            "type": "object",
            "properties": {
                "wing": {"type": "string", "description": "Wing to list rooms for (optional)"},
            },
        },
        "handler": tool_list_rooms,
    },
    "mempalace_get_taxonomy": {
        "description": "Full taxonomy: wing → room → drawer count",
        "input_schema": {"type": "object", "properties": {}},
        "handler": tool_get_taxonomy,
    },
    "mempalace_get_aaak_spec": {
        "description": "Get the AAAK dialect specification — the compressed memory format MemPalace uses. Call this if you need to read or write AAAK-compressed memories.",
        "input_schema": {"type": "object", "properties": {}},
        "handler": tool_get_aaak_spec,
    },
    "mempalace_kg_query": {
        "description": "Query the knowledge graph for an entity's relationships. Returns typed facts with temporal validity. E.g. 'Max' → child_of Alice, loves chess, does swimming. Filter by date with as_of to see what was true at a point in time.",
        "input_schema": {
            "type": "object",
            "properties": {
                "entity": {
                    "type": "string",
                    "description": "Entity to query (e.g. 'Max', 'MyProject', 'Alice')",
                },
                "as_of": {
                    "type": "string",
                    "description": "Date filter — only facts valid at this date (YYYY-MM-DD, optional)",
                },
                "direction": {
                    "type": "string",
                    "description": "outgoing (entity→?), incoming (?→entity), or both (default: both)",
                },
            },
            "required": ["entity"],
        },
        "handler": tool_kg_query,
    },
    "mempalace_kg_add": {
        "description": "Add a fact to the knowledge graph. Subject → predicate → object with optional time window. E.g. ('Max', 'started_school', 'Year 7', valid_from='2026-09-01'). Pass valid_to to backfill an already-ended historical fact in a single call.",
        "input_schema": {
            "type": "object",
            "properties": {
                "subject": {"type": "string", "description": "The entity doing/being something"},
                "predicate": {
                    "type": "string",
                    "description": "The relationship type (e.g. 'loves', 'works_on', 'daughter_of')",
                },
                "object": {"type": "string", "description": "The entity being connected to"},
                "valid_from": {
                    "type": "string",
                    "description": "When this became true (YYYY-MM-DD, optional)",
                },
                "valid_to": {
                    "type": "string",
                    "description": "When this stopped being true (YYYY-MM-DD, optional). Use for backfilling already-ended historical facts.",
                },
                "source_closet": {
                    "type": "string",
                    "description": "Closet ID where this fact appears (optional)",
                },
                "source_file": {
                    "type": "string",
                    "description": "Source file path the fact was extracted from (optional)",
                },
                "source_drawer_id": {
                    "type": "string",
                    "description": "Drawer ID the fact was extracted from (optional, RFC 002 provenance)",
                },
            },
            "required": ["subject", "predicate", "object"],
        },
        "handler": tool_kg_add,
    },
    "mempalace_kg_invalidate": {
        "description": "Mark a fact as no longer true. E.g. ankle injury resolved, job ended, moved house.",
        "input_schema": {
            "type": "object",
            "properties": {
                "subject": {"type": "string", "description": "Entity"},
                "predicate": {"type": "string", "description": "Relationship"},
                "object": {"type": "string", "description": "Connected entity"},
                "ended": {
                    "type": "string",
                    "description": "When it stopped being true (YYYY-MM-DD, default: today)",
                },
            },
            "required": ["subject", "predicate", "object"],
        },
        "handler": tool_kg_invalidate,
    },
    "mempalace_kg_timeline": {
        "description": "Chronological timeline of facts. Shows the story of an entity (or everything) in order.",
        "input_schema": {
            "type": "object",
            "properties": {
                "entity": {
                    "type": "string",
                    "description": "Entity to get timeline for (optional — omit for full timeline)",
                },
            },
        },
        "handler": tool_kg_timeline,
    },
    "mempalace_kg_stats": {
        "description": "Knowledge graph overview: entities, triples, current vs expired facts, relationship types.",
        "input_schema": {"type": "object", "properties": {}},
        "handler": tool_kg_stats,
    },
    "mempalace_traverse": {
        "description": "Walk the palace graph from a room. Shows connected ideas across wings — the tunnels. Like following a thread through the palace: start at 'chromadb-setup' in wing_code, discover it connects to wing_myproject (planning) and wing_user (feelings about it).",
        "input_schema": {
            "type": "object",
            "properties": {
                "start_room": {
                    "type": "string",
                    "description": "Room to start from (e.g. 'chromadb-setup', 'riley-school')",
                },
                "max_hops": {
                    "type": "integer",
                    "description": "How many connections to follow (default: 2)",
                },
            },
            "required": ["start_room"],
        },
        "handler": tool_traverse_graph,
    },
    "mempalace_find_tunnels": {
        "description": "Find rooms that bridge two wings — the hallways connecting different domains. E.g. what topics connect wing_code to wing_team?",
        "input_schema": {
            "type": "object",
            "properties": {
                "wing_a": {"type": "string", "description": "First wing (optional)"},
                "wing_b": {"type": "string", "description": "Second wing (optional)"},
            },
        },
        "handler": tool_find_tunnels,
    },
    "mempalace_graph_stats": {
        "description": "Palace graph overview: total rooms, tunnel connections, edges between wings.",
        "input_schema": {"type": "object", "properties": {}},
        "handler": tool_graph_stats,
    },
    "mempalace_create_tunnel": {
        "description": "Create a cross-wing tunnel linking two palace locations. Use when content in one project relates to another — e.g., an API design in project_api connects to a database schema in project_database.",
        "input_schema": {
            "type": "object",
            "properties": {
                "source_wing": {"type": "string", "description": "Wing of the source"},
                "source_room": {"type": "string", "description": "Room in the source wing"},
                "target_wing": {"type": "string", "description": "Wing of the target"},
                "target_room": {"type": "string", "description": "Room in the target wing"},
                "label": {"type": "string", "description": "Description of the connection"},
                "source_drawer_id": {
                    "type": "string",
                    "description": "Optional specific drawer ID",
                },
                "target_drawer_id": {
                    "type": "string",
                    "description": "Optional specific drawer ID",
                },
            },
            "required": ["source_wing", "source_room", "target_wing", "target_room"],
        },
        "handler": tool_create_tunnel,
    },
    "mempalace_list_tunnels": {
        "description": "List all explicit cross-wing tunnels. Optionally filter by wing.",
        "input_schema": {
            "type": "object",
            "properties": {
                "wing": {
                    "type": "string",
                    "description": "Filter tunnels by wing (shows tunnels where wing is source or target)",
                },
            },
        },
        "handler": tool_list_tunnels,
    },
    "mempalace_delete_tunnel": {
        "description": "Delete an explicit tunnel by its ID.",
        "input_schema": {
            "type": "object",
            "properties": {
                "tunnel_id": {"type": "string", "description": "Tunnel ID to delete"},
            },
            "required": ["tunnel_id"],
        },
        "handler": tool_delete_tunnel,
    },
    "mempalace_follow_tunnels": {
        "description": "Follow tunnels from a room to see what it connects to in other wings. Returns connected rooms with drawer previews.",
        "input_schema": {
            "type": "object",
            "properties": {
                "wing": {"type": "string", "description": "Wing to start from"},
                "room": {"type": "string", "description": "Room to follow tunnels from"},
            },
            "required": ["wing", "room"],
        },
        "handler": tool_follow_tunnels,
    },
    "mempalace_search": {
        "description": "Semantic search. Returns verbatim drawer content with similarity scores. IMPORTANT: 'query' must contain ONLY search keywords. Use 'context' for background. Results with cosine distance > max_distance are filtered out.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Short search query ONLY — keywords or a question. Max 250 chars.",
                    "maxLength": 250,
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results (default 5)",
                    "minimum": 1,
                    "maximum": 100,
                },
                "wing": {"type": "string", "description": "Filter by wing (optional)"},
                "room": {"type": "string", "description": "Filter by room (optional)"},
                "max_distance": {
                    "type": "number",
                    "description": "Max cosine distance threshold (0=identical, 2=opposite). Results further than this are dropped. Lower = stricter. Default 1.5. Set to 0 to disable.",
                },
                "context": {
                    "type": "string",
                    "description": "Background context for the search (optional). NOT used for embedding — only for future re-ranking.",
                },
            },
            "required": ["query"],
        },
        "handler": tool_search,
    },
    "mempalace_check_duplicate": {
        "description": "Check if content already exists in the palace before filing",
        "input_schema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "Content to check"},
                "threshold": {
                    "type": "number",
                    "description": "Similarity threshold 0-1 (default 0.9)",
                },
            },
            "required": ["content"],
        },
        "handler": tool_check_duplicate,
    },
    "mempalace_add_drawer": {
        "description": "File verbatim content as one receipt-owned logical source. source_id is required at execution even while older generated clients transition.",
        "input_schema": {
            "type": "object",
            "properties": {
                "wing": {"type": "string", "description": "Wing (project name)"},
                "room": {
                    "type": "string",
                    "description": "Room (aspect: backend, decisions, meetings...)",
                },
                "content": {
                    "type": "string",
                    "description": "Verbatim content to store — exact words, never summarized",
                },
                "source_id": {
                    "type": "string",
                    "description": "Required at execution: stable ID for the real note, message, or record. Reuse it for updates and deletion.",
                },
                "source_file": {
                    "type": "string",
                    "description": "Optional source label; only its basename is retained",
                },
                "added_by": {"type": "string", "description": "Who is filing this (default: mcp)"},
            },
            "required": ["wing", "room", "content"],
        },
        "handler": tool_add_drawer,
    },
    "mempalace_delete_drawer": {
        "description": "Delete a receipt-owned drawer and publish an auditable zero-output successor. source_id is required at execution.",
        "input_schema": {
            "type": "object",
            "properties": {
                "drawer_id": {"type": "string", "description": "ID of the drawer to delete"},
                "source_id": {
                    "type": "string",
                    "description": "Required at execution: stable logical source ID used when the drawer was filed",
                },
            },
            "required": ["drawer_id"],
        },
        "handler": tool_delete_drawer,
    },
    "mempalace_get_drawer": {
        "description": "Fetch a single drawer by ID — returns full content and metadata.",
        "input_schema": {
            "type": "object",
            "properties": {
                "drawer_id": {"type": "string", "description": "ID of the drawer to fetch"},
            },
            "required": ["drawer_id"],
        },
        "handler": tool_get_drawer,
    },
    "mempalace_list_drawers": {
        "description": "List drawers with pagination. Optional wing/room filter. Returns IDs, wings, rooms, and content previews.",
        "input_schema": {
            "type": "object",
            "properties": {
                "wing": {"type": "string", "description": "Filter by wing (optional)"},
                "room": {"type": "string", "description": "Filter by room (optional)"},
                "limit": {
                    "type": "integer",
                    "description": "Max results per page (default 20, max 100)",
                    "minimum": 1,
                    "maximum": 100,
                },
                "offset": {
                    "type": "integer",
                    "description": "Offset for pagination (default 0)",
                    "minimum": 0,
                },
            },
        },
        "handler": tool_list_drawers,
    },
    "mempalace_update_drawer": {
        "description": "Supersede a receipt-owned drawer's content and/or metadata. source_id is required at execution.",
        "input_schema": {
            "type": "object",
            "properties": {
                "drawer_id": {"type": "string", "description": "ID of the drawer to update"},
                "content": {
                    "type": "string",
                    "description": "New content (optional — omit to keep existing)",
                },
                "wing": {
                    "type": "string",
                    "description": "New wing (optional — omit to keep existing)",
                },
                "room": {
                    "type": "string",
                    "description": "New room (optional — omit to keep existing)",
                },
                "source_id": {
                    "type": "string",
                    "description": "Required at execution: stable logical source ID used when the drawer was filed",
                },
            },
            "required": ["drawer_id"],
        },
        "handler": tool_update_drawer,
    },
    "mempalace_diary_write": {
        "description": "Write to your personal agent diary in AAAK format. Your observations, thoughts, what you worked on, what matters. Each agent has their own diary with full history. Write in AAAK for compression — e.g. 'SESSION:2026-04-04|built.palace.graph+diary.tools|ALC.req:agent.diaries.in.aaak|★★★'. Use entity codes from the AAAK spec.",
        "input_schema": {
            "type": "object",
            "properties": {
                "agent_name": {
                    "type": "string",
                    "description": "Your name — each agent gets their own diary wing",
                },
                "entry": {
                    "type": "string",
                    "description": "Your diary entry in AAAK format — compressed, entity-coded, emotion-marked",
                },
                "topic": {
                    "type": "string",
                    "description": "Topic tag (optional, default: general)",
                },
                "wing": {
                    "type": "string",
                    "description": "Target wing for this diary entry (optional). If omitted, uses wing_{agent_name}. Use this to write diary entries to a project wing instead of an agent-specific wing.",
                },
                "source_id": {
                    "type": "string",
                    "description": "Optional stable retry ID. Reusing it supersedes the same diary entry instead of creating a duplicate.",
                },
            },
            "required": ["agent_name", "entry"],
        },
        "handler": tool_diary_write,
    },
    "mempalace_diary_read": {
        "description": "Read your recent diary entries (in AAAK). See what past versions of yourself recorded — your journal across sessions.",
        "input_schema": {
            "type": "object",
            "properties": {
                "agent_name": {
                    "type": "string",
                    "description": "Your name — each agent gets their own diary wing",
                },
                "last_n": {
                    "type": "integer",
                    "description": "Number of recent entries to read (default: 10)",
                },
                "wing": {
                    "type": "string",
                    "description": "Wing to read diary entries from (optional). If omitted, reads from wing_{agent_name}.",
                },
            },
            "required": ["agent_name"],
        },
        "handler": tool_diary_read,
    },
    "mempalace_hook_settings": {
        "description": (
            "Get or set hook behavior. silent_save: True = save directly "
            "(no MCP clutter), False = legacy blocking. desktop_toast: "
            "True = show desktop notification. Call with no args to view."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "silent_save": {
                    "type": "boolean",
                    "description": "True = silent direct save, False = blocking MCP calls",
                },
                "desktop_toast": {
                    "type": "boolean",
                    "description": "True = show desktop toast via notify-send",
                },
            },
        },
        "handler": tool_hook_settings,
    },
    "mempalace_memories_filed_away": {
        "description": "Check if a recent palace checkpoint was saved. Returns message count and timestamp.",
        "input_schema": {"type": "object", "properties": {}},
        "handler": tool_memories_filed_away,
    },
    "mempalace_reconnect": {
        "description": (
            "Force reconnect to the palace database. Use after external scripts or CLI commands"
            " modified the palace directly, which can leave the in-memory HNSW index stale."
        ),
        "input_schema": {
            "type": "object",
            "properties": {},
        },
        "handler": tool_reconnect,
    },
}


SUPPORTED_PROTOCOL_VERSIONS = [
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
]


def handle_request(request):
    method = request.get("method") or ""
    params = request.get("params") or {}
    req_id = request.get("id")

    if method == "initialize":
        client_version = params.get("protocolVersion", SUPPORTED_PROTOCOL_VERSIONS[-1])
        negotiated = (
            client_version
            if client_version in SUPPORTED_PROTOCOL_VERSIONS
            else SUPPORTED_PROTOCOL_VERSIONS[0]
        )
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mempalace", "version": __version__},
            },
        }
    elif method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    elif method.startswith("notifications/"):
        # Notifications (no id) never get a response per JSON-RPC spec
        return None
    elif method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": list_tool_specs(TOOLS)},
        }
    elif method == "tools/call":
        tool_name = params.get("name")
        tool_args = params.get("arguments") or {}
        try:
            result = dispatch_tool(TOOLS, tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(result, indent=2)}]},
            }
        except ToolDispatchError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": exc.code, "message": str(exc)},
            }
        except Exception:
            logger.exception(f"Tool error in {tool_name}")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": "Internal tool error"},
            }

    # Notifications (missing id) must never get a response
    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Unknown method: {method}"},
    }


def _restore_stdout():
    """Restore real stdout for MCP JSON-RPC output (see issue #225)."""
    global _REAL_STDOUT, _REAL_STDOUT_FD
    if _REAL_STDOUT_FD is not None:
        try:
            os.dup2(_REAL_STDOUT_FD, 1)
            os.close(_REAL_STDOUT_FD)
        except OSError:
            pass
        _REAL_STDOUT_FD = None
    sys.stdout = _REAL_STDOUT


def main():
    _restore_stdout()
    logger.info("MemPalace MCP Server starting...")
    # Pre-flight: probe HNSW capacity before any tool call so the warning
    # is visible at startup rather than on first use (#1222). Pure
    # filesystem read; never opens a chromadb client.
    _refresh_vector_disabled_flag(wait_timeout=None)
    while True:
        try:
            line = sys.stdin.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            request = json.loads(line)
            response = handle_request(request)
            if response is not None:
                sys.stdout.write(json.dumps(response) + "\n")
                sys.stdout.flush()
        except KeyboardInterrupt:
            break
        except Exception as e:
            logger.error(f"Server error: {e}")


if __name__ == "__main__":
    main()
