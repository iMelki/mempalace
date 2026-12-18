"""ChromaDB-backed MemPalace storage backend (RFC 001 reference implementation)."""

import datetime as _dt
import logging
import os
import sqlite3
import threading
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import chromadb
from chromadb.errors import NotFoundError as _ChromaNotFoundError

try:
    from chromadb.errors import InvalidCollectionException as _ChromaInvalidCollectionError
except ImportError:  # pragma: no cover - older chromadb versions
    _ChromaInvalidCollectionError = _ChromaNotFoundError

from ..palace_identity import (
    PalaceIdentity,
    PalaceIdentityError,
    capture_palace_identity,
    require_file_ids_under,
    resolve_palace_path,
)
from .base import (
    BaseBackend,
    BaseCollection,
    EmbeddingVisibilityError,
    GetResult,
    HealthStatus,
    PalaceNotFoundError,
    PalaceRef,
    QueryResult,
    UnsupportedFilterError,
    _IncludeSpec,
)

logger = logging.getLogger(__name__)


_REQUIRED_OPERATORS = frozenset({"$eq", "$ne", "$in", "$nin", "$and", "$or", "$contains"})
_OPTIONAL_OPERATORS = frozenset({"$gt", "$gte", "$lt", "$lte"})
_SUPPORTED_OPERATORS = _REQUIRED_OPERATORS | _OPTIONAL_OPERATORS

# HNSW tuning to prevent link_lists.bin bloat on large mines (#344).
#
# With default params (batch_size=100, sync_threshold=1000, initial capacity
# 1000), inserting tens of thousands of drawers triggers ~30 index resizes
# and hundreds of persistDirty() calls. persistDirty uses relative seek
# positioning in link_lists.bin; accumulated seek drift across resize cycles
# causes the OS to extend the sparse file with zero-filled regions, each
# cycle compounding the next. Result: link_lists.bin grows into hundreds of
# GB sparse, after which `status`/`search`/`repair` segfault.
#
# Setting large batch and sync thresholds at collection creation defers
# persistence until a single large batch completes, breaking the resize+
# persist feedback loop. Empirically validated on a 39,792-drawer rebuild
# (palace 376 MB, link_lists.bin 0 bytes, no segfault) in 2026-04.
#
# Note: chromadb 1.5.x exposes a `collection.modify(configuration={"hnsw":
# {"batch_size": ..., "sync_threshold": ...}})` retrofit path for already-
# created collections (`UpdateHNSWConfiguration` in chromadb's API), but
# this PR doesn't pursue that — once link_lists.bin has bloated, the index
# is already corrupt and the only known recovery is a fresh mine.
_HNSW_BLOAT_GUARD = {
    "hnsw:batch_size": 50_000,
    "hnsw:sync_threshold": 50_000,
}


def _validate_where(where: Optional[dict]) -> None:
    """Scan a where-clause for unknown operators and raise ``UnsupportedFilterError``.

    Spec (RFC 001 §1.4): silent dropping of unknown operators is forbidden.
    """
    if not where:
        return
    stack = [where]
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        for k, v in node.items():
            if k.startswith("$") and k not in _SUPPORTED_OPERATORS:
                raise UnsupportedFilterError(f"operator {k!r} not supported by chroma backend")
            if isinstance(v, dict):
                stack.append(v)
            elif isinstance(v, list):
                stack.extend(x for x in v if isinstance(x, dict))


def _segment_appears_healthy(seg_dir: str) -> bool:
    """Return True if a chromadb HNSW segment dir looks intact.

    Sniff-tests the chromadb-written segment metadata file
    (``index_metadata.pickle``) for its expected format bytes without
    parsing it. ChromaDB writes that file after a successful HNSW flush;
    a complete write starts with byte ``0x80`` and ends with byte
    ``0x2e`` (the protocol/terminator byte sequence chromadb serializes
    with). If both bytes are present and the file is non-trivially sized,
    chromadb will load the segment cleanly even when its on-disk mtime
    trails ``chroma.sqlite3`` — which is the *steady state* under
    chromadb 1.5.x's async batched flush, not corruption.

    A missing metadata file is treated as "fresh / never-flushed" and
    considered healthy. Renaming an empty dir orphans nothing, and a
    real corruption case manifests as a present-but-malformed file or a
    chromadb load error caught downstream by palace-daemon's
    ``_auto_repair`` retry path.

    Deliberately format-sniffs only; never deserializes. Deserialization
    can execute arbitrary code, and the byte-sniff is sufficient to
    distinguish a complete write from truncation, zero-fill, or
    partial-flush corruption.

    Assumes pickle protocol >= 2 (``0x80`` PROTO marker). Matches what
    chromadb writes today; if a future chromadb version emits protocol
    0/1 segments, this check would start returning False on healthy
    files and quarantine_stale_hnsw would conservatively rename them
    out of the way (lazy rebuild on next open recovers).
    """
    meta_path = os.path.join(seg_dir, "index_metadata.pickle")
    if not os.path.isfile(meta_path):
        # No metadata file yet — segment hasn't flushed (fresh / empty).
        # Renaming would orphan nothing; consider healthy.
        return True
    try:
        size = os.path.getsize(meta_path)
        # A real chromadb metadata file is at least tens of bytes; a
        # smaller-than-floor file is almost certainly truncated.
        if size < 16:
            return False
        with open(meta_path, "rb") as f:
            head = f.read(2)
            f.seek(-1, 2)  # last byte
            tail = f.read(1)
    except OSError:
        return False
    return len(head) == 2 and head[0] == 0x80 and tail == b"\x2e"


def quarantine_stale_hnsw(palace_path: str, stale_seconds: float = 300.0) -> list[str]:
    """Rename HNSW segment dirs that are both stale-by-mtime AND fail an
    integrity sniff-test.

    Catches the segfault failure mode from #823 (semantic search stale
    after ``add_drawer``), observed at neo-cortex-mcp#2 (SIGSEGV on
    ``count()`` with chromadb 1.5.5), and acknowledged as by-design at
    chroma-core/chroma#2594. Renaming a corrupt segment lets chromadb
    rebuild lazily on next open instead of segfaulting.

    Two-stage check:

    1. **mtime gate.** If ``chroma.sqlite3`` is less than
       ``stale_seconds`` newer than the segment's ``data_level0.bin``,
       skip — chromadb is in normal write-path territory.

    2. **Integrity gate** (``_segment_appears_healthy``). Even when the
       mtime gap exceeds the threshold, a segment whose
       ``index_metadata.pickle`` passes a format sniff-test is healthy:
       chromadb 1.5.x flushes HNSW state asynchronously and a clean
       shutdown does NOT force-flush, so the on-disk HNSW is *always*
       somewhat older than ``chroma.sqlite3``. Production observation
       (2026-04-26 disks daemon): three of three segments quarantined
       on every cold start, with 538-557s gaps, leaving the 151K-drawer
       palace with vector_ranked=0 until rebuild. Renaming a healthy
       segment based on mtime alone destroys a valid index — chromadb
       creates an empty replacement, orphaning every drawer in sqlite
       from vector recall until the operator runs ``mempalace repair
       --mode rebuild`` (15+ min on a 151K palace).

    Only segments that pass stage 1 (suspiciously stale) AND fail stage
    2 (metadata file truncated, zero-filled, or absent-with-data) are
    renamed to ``<uuid>.drift-<timestamp>``. The original directory is
    renamed, not deleted, so recovery remains possible if the heuristic
    misfires.

    The default threshold (5 min) is advisory under daemon-strict; the
    integrity gate is what actually distinguishes corruption from flush
    lag. The threshold still matters for the cross-machine replication
    case (#823), where it bounds how stale a Syncthing-replicated
    segment can be before we look harder at it.

    Args:
        palace_path: path to the palace directory containing ``chroma.sqlite3``
        stale_seconds: minimum mtime gap to *consider* a segment for quarantine

    Returns:
        List of paths that were quarantined (empty if nothing actually
        looked corrupt).
    """
    db_path = os.path.join(palace_path, "chroma.sqlite3")
    if not os.path.isfile(db_path):
        return []
    try:
        sqlite_mtime = os.path.getmtime(db_path)
    except OSError:
        return []

    moved: list[str] = []
    try:
        entries = os.listdir(palace_path)
    except OSError:
        return []

    for name in entries:
        if "-" not in name or name.startswith(".") or ".drift-" in name:
            continue
        seg_dir = os.path.join(palace_path, name)
        if not os.path.isdir(seg_dir):
            continue
        hnsw_bin = os.path.join(seg_dir, "data_level0.bin")
        if not os.path.isfile(hnsw_bin):
            continue
        try:
            hnsw_mtime = os.path.getmtime(hnsw_bin)
        except OSError:
            continue
        if sqlite_mtime - hnsw_mtime < stale_seconds:
            continue

        # Stage 2: integrity gate. mtime drift is necessary but not
        # sufficient — chromadb's async flush makes drift the steady-
        # state condition. A healthy segment metadata file proves
        # chromadb can open the segment without segfault; don't
        # quarantine a healthy index.
        if _segment_appears_healthy(seg_dir):
            logger.info(
                "HNSW mtime gap %.0fs on %s exceeds threshold but segment "
                "metadata file is intact — flush-lag, not corruption. "
                "Leaving in place.",
                sqlite_mtime - hnsw_mtime,
                seg_dir,
            )
            continue

        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        target = f"{seg_dir}.drift-{stamp}"
        try:
            os.rename(seg_dir, target)
            moved.append(target)
            logger.warning(
                "Quarantined corrupt HNSW segment %s (sqlite %.0fs newer than HNSW, integrity check failed); renamed to %s",
                seg_dir,
                sqlite_mtime - hnsw_mtime,
                target,
            )
        except OSError:
            logger.exception("Failed to quarantine corrupt HNSW segment %s", seg_dir)
    return moved


def _vector_segment_id(palace_path: str, collection_name: str) -> Optional[str]:
    """Return the VECTOR segment UUID for ``collection_name`` or ``None``.

    Reads ``chroma.sqlite3`` directly so we never have to load a segment
    that may segfault on open (#1222 is exactly this case).
    """
    db_path = os.path.join(palace_path, "chroma.sqlite3")
    if not os.path.isfile(db_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                """
                SELECT s.id
                FROM segments s
                JOIN collections c ON s.collection = c.id
                WHERE c.name = ? AND s.scope = 'VECTOR'
                LIMIT 1
                """,
                (collection_name,),
            ).fetchone()
            return row[0] if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


class _PersistentDataStub:
    """Minimal stand-in for chromadb's ``PersistentData`` during safe unpickling.

    Accepts any constructor args so pickle's REDUCE opcode succeeds,
    captures ``__setstate__`` into ``__dict__``. Only used by
    :func:`_hnsw_element_count` — never persisted, never re-pickled.
    """

    def __init__(self, *args, **kwargs):
        # Some chromadb versions pickle PersistentData by passing init args
        # positionally via REDUCE. We don't care about reconstructing the
        # object faithfully — we only need the id_to_label dict — so swallow
        # all positional args and re-expose the relevant attributes via
        # __setstate__ or __dict__ population further down.
        pass

    def __setstate__(self, state):
        if isinstance(state, dict):
            self.__dict__.update(state)
        elif isinstance(state, tuple) and len(state) == 2 and isinstance(state[1], dict):
            # (slot_state, dict_state) two-tuple form — only the dict part has
            # the named attributes we care about.
            self.__dict__.update(state[1])


class _SafePersistentDataUnpickler:
    """Whitelist-only unpickler for ``index_metadata.pickle``.

    Allows only ``PersistentData`` from chromadb's HNSW module; everything
    else raises ``UnpicklingError``. Standard container types (dict, list,
    tuple, str, int, float) are handled by the pickle machinery itself
    and don't need allowlisting via ``find_class`` — only constructed
    classes do.

    This is the same trust model chromadb uses (it pickles its own files),
    but with a tight class allowlist so a tampered file can't instantiate
    arbitrary classes during deserialization.
    """

    _ALLOWED = frozenset(
        {
            (
                "chromadb.segment.impl.vector.local_persistent_hnsw",
                "PersistentData",
            ),
        }
    )

    @classmethod
    def load(cls, path: str):
        import pickle

        class _Restricted(pickle.Unpickler):
            def find_class(self, module: str, name: str):
                if (module, name) in cls._ALLOWED:
                    return _PersistentDataStub
                raise pickle.UnpicklingError(f"disallowed class: {module}.{name}")

        with open(path, "rb") as f:
            return _Restricted(f).load()


# Memo for :func:`_hnsw_element_count`, keyed on the pickle's own stat
# identity. MEASURED (#51): index_metadata.pickle is 127 618 430 bytes and
# holds 1 005 405 ``id_to_label`` entries; a raw whole-file read costs
# 0.066-0.081s (it is already in the OS page cache) while rebuilding the
# dict costs 0.88-1.69s. That CPU is provably redundant — the file had not
# changed in 28 days while chroma.sqlite3 was written continuously, yet the
# capacity probe's cache key fuses both files, so every sqlite write forced
# a re-unpickle of an unchanged pickle. Repeating the unpickle when
# (dev, ino, mtime_ns, size) is unchanged adds no new trust assumption: it
# is the exact tuple ``_hnsw_capacity_probe_key`` already treats as proof
# of identity, applied one level down.
_HNSW_ELEMENT_COUNT_MEMO: dict = {}
_HNSW_ELEMENT_COUNT_MEMO_LOCK = threading.Lock()
_HNSW_ELEMENT_COUNT_MEMO_MAX = 4


def _pickle_cache_identity(path: str) -> tuple:
    try:
        st = os.stat(path)
        return (os.path.normcase(path), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return (os.path.normcase(path), None, None, None, None)


def _hnsw_element_count(palace_path: str, segment_id: str) -> Optional[int]:
    """Return the element count chromadb thinks the HNSW segment holds.

    Memoized on the pickle's stat identity — see
    ``_HNSW_ELEMENT_COUNT_MEMO`` for the measured cost this avoids.

    Reads ``index_metadata.pickle`` via a tight-allowlist unpickler and
    counts ``id_to_label`` entries. This is the count chromadb consults
    when sizing/loading the HNSW index on next open — distinct from
    hnswlib's internal ``cur_element_count`` in the binary files. For
    #1222's divergence check this is the number that matters, because it
    is what gets compared against ``count() * resize_factor`` when
    chromadb decides whether to resize HNSW on load.

    Uses :class:`_SafePersistentDataUnpickler` rather than chromadb's own
    ``PersistentData.load_from_file`` so the probe works even when
    ``hnswlib`` is not installed (chromadb's persistent_hnsw module
    imports hnswlib at module load — a probe that requires hnswlib would
    refuse to run in environments where the segfault risk is moot
    anyway). The allowlisted unpickler is also the safer default: the
    pickle file is owned by the same user, but a tighter trust boundary
    costs us nothing.

    Returns ``None`` when the file is absent (fresh / never-flushed
    segment) or the unpickle fails. Callers treat ``None`` as "unknown".
    """
    pickle_path = os.path.join(palace_path, segment_id, "index_metadata.pickle")
    identity = _pickle_cache_identity(pickle_path)
    with _HNSW_ELEMENT_COUNT_MEMO_LOCK:
        if identity in _HNSW_ELEMENT_COUNT_MEMO:
            return _HNSW_ELEMENT_COUNT_MEMO[identity]
    value = _read_hnsw_element_count(pickle_path)
    with _HNSW_ELEMENT_COUNT_MEMO_LOCK:
        _HNSW_ELEMENT_COUNT_MEMO[identity] = value
        while len(_HNSW_ELEMENT_COUNT_MEMO) > _HNSW_ELEMENT_COUNT_MEMO_MAX:
            _HNSW_ELEMENT_COUNT_MEMO.pop(next(iter(_HNSW_ELEMENT_COUNT_MEMO)))
    return value


def _clear_hnsw_element_count_memo() -> None:
    """Drop every memoized pickle element count (repair / reconnect paths)."""
    with _HNSW_ELEMENT_COUNT_MEMO_LOCK:
        _HNSW_ELEMENT_COUNT_MEMO.clear()


def _read_hnsw_element_count(pickle_path: str) -> Optional[int]:
    """Uncached read of ``index_metadata.pickle``; see :func:`_hnsw_element_count`."""
    if not os.path.isfile(pickle_path):
        return None
    try:
        pd = _SafePersistentDataUnpickler.load(pickle_path)
        # ChromaDB serializes PersistentData differently across versions:
        # 1.5.x writes a plain dict via ``__reduce_ex__``; older versions
        # pickled the class instance and rely on ``__setstate__`` to
        # populate ``__dict__``. Handle both shapes.
        if isinstance(pd, dict):
            id_to_label = pd.get("id_to_label")
        else:
            id_to_label = getattr(pd, "id_to_label", None)
        if isinstance(id_to_label, dict):
            return len(id_to_label)
        return None
    except Exception:
        logger.debug("_hnsw_element_count failed for %s", pickle_path, exc_info=True)
        return None


# Divergence threshold: chromadb's HNSW flushes asynchronously, so HNSW
# typically lags sqlite by up to ``sync_threshold`` records under active
# write load — that's the *brute-force batch* that hasn't been compacted
# into HNSW yet, plus the un-persisted tail beyond the last sync. Two
# synchronization windows worth (2 × sync_threshold) is a safe steady-
# state ceiling; anything past that is real divergence, not flush-lag.
#
# The threshold floor scales with whatever ``hnsw:sync_threshold`` the
# collection was created with (read via :func:`_read_sync_threshold`).
# ``_HNSW_DIVERGENCE_FALLBACK_FLOOR`` is the floor used when we can't
# read the collection metadata (older palaces missing the row, sqlite
# unreadable). 2000 = 2 × chromadb's default sync_threshold of 1000.
#
# Why dynamic: PR #1191 set ``hnsw:sync_threshold = 50_000`` to prevent
# index bloat, which means flush-lag can grow up to 50K naturally. A
# fixed 2000 floor would flag every actively-written palace as DIVERGED
# the moment its queue exceeded 10% of sqlite_count, even though chromadb
# is behaving correctly. The floor must scale with sync_threshold to
# distinguish real corruption (#1222 was 176 613 missing of 192 997 —
# orders of magnitude past 2 × any reasonable sync_threshold) from
# expected steady-state lag.
_HNSW_DIVERGENCE_FALLBACK_FLOOR = 2000
_HNSW_DIVERGENCE_FRACTION = 0.10


def _read_sync_threshold(palace_path: str, collection_name: str) -> int:
    """Return the ``hnsw:sync_threshold`` for a collection, or 1000 default.

    The configured sync_threshold drives chromadb's HNSW flush cadence —
    larger values mean fewer, bigger flushes (less index-bloat risk per
    PR #1191) but also larger steady-state lag between
    ``index_metadata.pickle`` and the live sqlite count. The divergence
    probe scales its tolerance to ``2 × sync_threshold`` so that lag is
    not mistaken for corruption.

    Falls back to 1000 (chromadb's own default) if the collection has no
    explicit setting — matches what older mempalace palaces were created
    with before PR #1191.
    """
    db_path = os.path.join(palace_path, "chroma.sqlite3")
    if not os.path.isfile(db_path):
        return 1000
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT cm.int_value
                FROM collection_metadata cm
                JOIN collections c ON cm.collection_id = c.id
                WHERE c.name = ? AND cm.key = 'hnsw:sync_threshold'
                """,
                (collection_name,),
            )
            row = cur.fetchone()
            if row and row[0] is not None:
                return int(row[0])
            return 1000
        finally:
            conn.close()
    except Exception:
        logger.debug("_read_sync_threshold failed", exc_info=True)
        return 1000


def hnsw_capacity_status(palace_path: str, collection_name: str = "mempalace_drawers") -> dict:
    """Compare sqlite embedding count against HNSW element count.

    The #1222 failure mode: ``max_elements`` froze at 16 384 while sqlite
    accumulated 192 997 embeddings. Every subsequent tool call segfaulted
    when chromadb tried to load the undersized HNSW. This probe runs
    *before* anything touches the segment so we can warn (or fall back to
    BM25) instead of crashing.

    Returns a dict with:

    * ``segment_id``       — VECTOR segment UUID, or ``None`` if no palace
    * ``sqlite_count``     — embeddings present in chroma.sqlite3
    * ``hnsw_count``       — elements chromadb's pickle knows about
    * ``divergence``       — ``sqlite_count - hnsw_count`` when both known
    * ``diverged``         — True when divergence exceeds the threshold
    * ``status``           — ``"ok"`` | ``"diverged"`` | ``"unknown"``
    * ``message``          — human-readable summary

    Never raises — a probe that throws would defeat the point.
    """
    out: dict[str, Any] = {
        "segment_id": None,
        "sqlite_count": None,
        "hnsw_count": None,
        "divergence": None,
        "diverged": False,
        "status": "unknown",
        "message": "",
    }

    try:
        seg_id = _vector_segment_id(palace_path, collection_name)
        out["segment_id"] = seg_id

        sqlite_count = _sqlite_embedding_count(palace_path, collection_name)
        out["sqlite_count"] = sqlite_count

        if seg_id is None or sqlite_count is None:
            out["message"] = "palace state unreadable; skipping HNSW capacity check"
            return out

        hnsw_count = _hnsw_element_count(palace_path, seg_id)
        out["hnsw_count"] = hnsw_count

        sync_threshold = _read_sync_threshold(palace_path, collection_name)
        # Two synchronization windows worth — see comment above
        # _HNSW_DIVERGENCE_FALLBACK_FLOOR for the rationale.
        divergence_floor = max(_HNSW_DIVERGENCE_FALLBACK_FLOOR, 2 * sync_threshold)

        if hnsw_count is None:
            # No pickle yet — segment hasn't persisted metadata. Could be
            # fresh-but-unflushed (normal) or interrupted-mid-flush (bad).
            # We can't distinguish without the pickle, so only flag
            # divergence when sqlite holds clearly more than two flush
            # windows worth — same threshold as the with-pickle path.
            if sqlite_count > divergence_floor:
                out["status"] = "diverged"
                out["diverged"] = True
                out["divergence"] = sqlite_count
                out["message"] = (
                    f"sqlite holds {sqlite_count:,} embeddings but the HNSW segment "
                    "has never flushed metadata — vector search will return nothing "
                    "until the segment is rebuilt. Run `mempalace repair`."
                )
            else:
                out["message"] = "HNSW segment metadata not yet flushed; skipping"
            return out

        divergence = sqlite_count - hnsw_count
        out["divergence"] = divergence
        threshold = max(divergence_floor, int(sqlite_count * _HNSW_DIVERGENCE_FRACTION))
        if divergence > threshold:
            out["status"] = "diverged"
            out["diverged"] = True
            pct = 100.0 * divergence / max(sqlite_count, 1)
            out["message"] = (
                f"HNSW index holds {hnsw_count:,} elements but sqlite has "
                f"{sqlite_count:,} embeddings — {divergence:,} drawers ({pct:.0f}%) "
                "are invisible to vector search. Run `mempalace repair` to rebuild."
            )
        else:
            out["status"] = "ok"
            out["message"] = (
                f"HNSW {hnsw_count:,} / sqlite {sqlite_count:,} (within flush-lag tolerance)"
            )
    except Exception:
        logger.debug("hnsw_capacity_status failed", exc_info=True)
        out["message"] = "HNSW capacity probe raised; skipping"
    return out


def _sqlite_embedding_count(palace_path: str, collection_name: str) -> Optional[int]:
    """Count rows in chroma.sqlite3.embeddings for ``collection_name``.

    Mirrors :func:`mempalace.repair.sqlite_drawer_count` but kept in this
    module so the backend probe doesn't pull in the repair CLI module.
    """
    db_path = os.path.join(palace_path, "chroma.sqlite3")
    if not os.path.isfile(db_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            # Semi-join, not a 3-way join. MEASURED (#51): the join form
            # plans as SCAN e USING COVERING INDEX + two index probes per
            # row, so it pays for every embeddings row in the file —
            # including 1 411 177 orphan rows (57.5% of 2 455 263) left by
            # quarantined segments. The IN-subquery plans as SEARCH
            # embeddings USING COVERING INDEX (segment_id=?). Identical
            # semantics and identical result (1 030 543, verified 9/9
            # paired runs); 2.0-2.4s -> 0.42-0.52s.
            row = conn.execute(
                """
                SELECT COUNT(*)
                FROM embeddings
                WHERE segment_id IN (
                    SELECT s.id
                    FROM segments s
                    JOIN collections c ON s.collection = c.id
                    WHERE c.name = ?
                )
                """,
                (collection_name,),
            ).fetchone()
            return int(row[0]) if row and row[0] is not None else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _pin_hnsw_threads(collection) -> None:
    """Best-effort retrofit: pin ``hnsw:num_threads=1`` on an existing collection.

    Fresh collections set this via ``metadata=`` at creation. Legacy palaces
    built before that change keep the default (parallel insert) and can hit
    the HNSW race described in #974/#965. ChromaDB's
    ``collection.modify(configuration=...)`` lets us re-apply ``num_threads=1``
    in memory at load time so every new process is protected.

    Note: in chromadb 1.5.x the modified ``configuration_json["hnsw"]`` does
    not persist to disk across ``PersistentClient`` reopens, so this must
    run on every ``get_collection`` call, not just once.
    """
    metadata = getattr(collection, "metadata", None)
    if isinstance(metadata, dict) and metadata.get("hnsw:num_threads") == 1:
        return

    try:
        from chromadb.api.collection_configuration import (
            UpdateCollectionConfiguration,
            UpdateHNSWConfiguration,
        )
    except ImportError:
        logger.debug("_pin_hnsw_threads configuration API unavailable", exc_info=True)
    else:
        try:
            collection.modify(
                configuration=UpdateCollectionConfiguration(
                    hnsw=UpdateHNSWConfiguration(num_threads=1)
                )
            )
            return
        except Exception:
            logger.debug("_pin_hnsw_threads configuration retrofit failed", exc_info=True)

    if not isinstance(metadata, dict):
        return

    fallback_metadata = dict(metadata)
    fallback_metadata["hnsw:num_threads"] = 1
    try:
        collection.modify(metadata=fallback_metadata)
    except ValueError as exc:
        if "distance function" not in str(exc):
            logger.debug("_pin_hnsw_threads metadata retrofit failed", exc_info=True)
            return
        fallback_metadata.pop("hnsw:space", None)
        try:
            collection.modify(metadata=fallback_metadata)
        except Exception:
            logger.debug(
                "_pin_hnsw_threads metadata retrofit failed after dropping hnsw:space",
                exc_info=True,
            )
    except Exception:
        logger.debug("_pin_hnsw_threads metadata retrofit failed", exc_info=True)


_BLOB_FIX_MARKER = ".blob_seq_ids_migrated"


def _fix_blob_seq_ids(palace_path: str) -> None:
    """Fix ChromaDB 0.6.x -> 1.5.x migration bug: BLOB seq_ids -> INTEGER.

    ChromaDB 0.6.x stored seq_id as big-endian 8-byte BLOBs. ChromaDB 1.5.x
    expects INTEGER. The auto-migration doesn't convert existing rows, causing
    the Rust compactor to crash with "mismatched types; Rust type u64 (as SQL
    type INTEGER) is not compatible with SQL type BLOB".

    Scoped to the ``embeddings`` table only. The ``max_seq_id`` table used
    to be included in this loop, but chromadb 1.5.x writes its own BLOB
    format there (``b'\\x11\\x11'`` + 6 ASCII digits). Misinterpreting that
    format via ``int.from_bytes(..., 'big')`` yields a ~1.23e18 integer
    that silently suppresses every subsequent write for the affected
    segment (``embeddings_queue`` filters on ``seq_id > start``). chromadb
    owns the ``max_seq_id`` column — we leave it alone. Palaces already
    poisoned by the old behaviour can be repaired via
    ``mempalace repair --mode max-seq-id``.

    Defense-in-depth: rows with the sysdb-10 ``b'\\x11\\x11'`` prefix in
    ``embeddings`` are skipped rather than converted. Real 0.6.x BLOBs are
    pure big-endian u64 with no text prefix, so the prefix check is a
    no-op for genuine legacy data.

    Must run BEFORE PersistentClient is created (the compactor fires on init).

    Opening a Python sqlite3 connection against a ChromaDB 1.5.x WAL-mode
    database leaves state that segfaults the next PersistentClient call. After
    the migration has run once successfully, a marker file is written so
    subsequent opens skip the sqlite connection entirely. Already-migrated
    palaces can touch the marker manually to opt into the fast path.
    """
    db_path = os.path.join(palace_path, "chroma.sqlite3")
    if not os.path.isfile(db_path):
        return
    marker = os.path.join(palace_path, _BLOB_FIX_MARKER)
    if os.path.isfile(marker):
        return
    try:
        with sqlite3.connect(db_path) as conn:
            try:
                rows = conn.execute(
                    "SELECT rowid, seq_id FROM embeddings WHERE typeof(seq_id) = 'blob'"
                ).fetchall()
            except sqlite3.OperationalError:
                return
            safe_rows = [(rowid, blob) for rowid, blob in rows if not blob.startswith(b"\x11\x11")]
            skipped = len(rows) - len(safe_rows)
            if skipped:
                logger.warning(
                    "Skipped %d sysdb-10-format BLOB seq_id(s) in embeddings (not converting)",
                    skipped,
                )
            if safe_rows:
                updates = [
                    (int.from_bytes(blob, byteorder="big"), rowid) for rowid, blob in safe_rows
                ]
                conn.executemany("UPDATE embeddings SET seq_id = ? WHERE rowid = ?", updates)
                logger.info("Fixed %d BLOB seq_ids in embeddings", len(updates))
                conn.commit()
    except Exception:
        logger.exception("Could not fix BLOB seq_ids in %s", db_path)
        return
    # Write marker whether or not rows needed migration — the palace is now
    # confirmed to be in the INTEGER-seq_id state and future opens can skip the
    # sqlite3.connect() entirely.
    try:
        Path(marker).touch()
    except OSError:
        logger.exception("Could not write migration marker %s", marker)


# ---------------------------------------------------------------------------
# Collection adapter
# ---------------------------------------------------------------------------


def _as_list(v: Any) -> list:
    """Coerce possibly-None scalar-or-list into a list (defensive for chroma nulls)."""
    if v is None:
        return []
    if isinstance(v, list):
        return v
    return [v]


@dataclass(frozen=True)
class _CollectionOrigin:
    """Everything needed to fetch this collection again after a palace reopen.

    ``identity`` is the verified palace identity captured once, when the collection was
    opened (see :mod:`mempalace.palace_identity`). The client lookup, a reopen and the
    write lock all take it and refuse when it no longer verifies; none of them resolves a
    path again. ``requested_path`` keeps the caller's own spelling for callers that need it.
    """

    backend: Any  # weakref.ref[ChromaBackend]; weak so a handle never pins a backend
    identity: PalaceIdentity
    collection_name: str
    ef_kwargs: dict = field(default_factory=dict)
    requested_path: Optional[str] = None

    @property
    def palace_path(self) -> str:
        """The resolved palace directory captured at open."""
        return self.identity.path


class ChromaCollection(BaseCollection):
    """Thin adapter translating ChromaDB dict returns into typed results."""

    def __init__(self, collection, *, origin=None):
        self._collection = collection
        # Where this handle came from, when the backend created it: enough to
        # fetch an equivalent handle again after the palace is reopened. None
        # for handles built directly (legacy callers and unit tests), which
        # simply means the recovery path on get_exact_embeddings is unavailable.
        self._origin = origin

    def _rebind(self, client, identity: Optional[PalaceIdentity] = None) -> None:
        """Point this handle at the same collection inside a reopened palace.

        With ``identity`` the handle refuses unless it was opened on that very directory.
        """
        if self._origin is None:
            raise RuntimeError("this collection handle cannot be rebound")
        if identity is not None and self._origin.identity.key != identity.key:
            raise PalaceIdentityError(
                f"palace identity refused: this handle was opened on {self._origin.palace_path}, "
                f"not on the reopened directory {identity.path}; it is not rebound."
            )
        collection = client.get_collection(self._origin.collection_name, **self._origin.ef_kwargs)
        _pin_hnsw_threads(collection)
        self._collection = collection

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def add(self, *, documents, ids, metadatas=None, embeddings=None):
        kwargs: dict[str, Any] = {"documents": documents, "ids": ids}
        if metadatas is not None:
            kwargs["metadatas"] = metadatas
        if embeddings is not None:
            kwargs["embeddings"] = embeddings
        self._collection.add(**kwargs)

    def upsert(self, *, documents, ids, metadatas=None, embeddings=None):
        kwargs: dict[str, Any] = {"documents": documents, "ids": ids}
        if metadatas is not None:
            kwargs["metadatas"] = metadatas
        if embeddings is not None:
            kwargs["embeddings"] = embeddings
        self._collection.upsert(**kwargs)

    def update(
        self,
        *,
        ids,
        documents=None,
        metadatas=None,
        embeddings=None,
    ):
        if documents is None and metadatas is None and embeddings is None:
            raise ValueError("update requires at least one of documents, metadatas, embeddings")
        kwargs: dict[str, Any] = {"ids": ids}
        if documents is not None:
            kwargs["documents"] = documents
        if metadatas is not None:
            kwargs["metadatas"] = metadatas
        if embeddings is not None:
            kwargs["embeddings"] = embeddings
        self._collection.update(**kwargs)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def query(
        self,
        *,
        query_texts=None,
        query_embeddings=None,
        n_results=10,
        where=None,
        where_document=None,
        include=None,
    ) -> QueryResult:
        _validate_where(where)
        _validate_where(where_document)

        if (query_texts is None) == (query_embeddings is None):
            raise ValueError("query requires exactly one of query_texts or query_embeddings")
        chosen = query_texts if query_texts is not None else query_embeddings
        if not chosen:
            raise ValueError("query input must be a non-empty list")

        spec = _IncludeSpec.resolve(include, default_distances=True)
        chroma_include: list[str] = []
        if spec.documents:
            chroma_include.append("documents")
        if spec.metadatas:
            chroma_include.append("metadatas")
        if spec.distances:
            chroma_include.append("distances")
        if spec.embeddings:
            chroma_include.append("embeddings")

        kwargs: dict[str, Any] = {
            "n_results": n_results,
            "include": chroma_include,
        }
        if query_texts is not None:
            kwargs["query_texts"] = query_texts
        if query_embeddings is not None:
            kwargs["query_embeddings"] = query_embeddings
        if where is not None:
            kwargs["where"] = where
        if where_document is not None:
            kwargs["where_document"] = where_document

        raw = self._collection.query(**kwargs)

        num_queries = (
            len(query_texts)
            if query_texts is not None
            else (len(query_embeddings) if query_embeddings is not None else 1)
        )

        ids = raw.get("ids") or []
        if not ids:
            return QueryResult.empty(
                num_queries=num_queries,
                embeddings_requested=spec.embeddings,
            )

        documents = raw.get("documents") or [[] for _ in ids]
        metadatas = raw.get("metadatas") or [[] for _ in ids]
        distances = raw.get("distances") or [[] for _ in ids]
        embeddings_raw = raw.get("embeddings") if spec.embeddings else None

        def _none_list_to_empty(outer):
            return [(inner or []) for inner in outer]

        return QueryResult(
            ids=_none_list_to_empty(ids),
            documents=_none_list_to_empty(documents),
            metadatas=_none_list_to_empty(metadatas),
            distances=_none_list_to_empty(distances),
            embeddings=(
                [list(inner) for inner in embeddings_raw]
                if spec.embeddings and embeddings_raw is not None
                else None
            ),
        )

    def get(
        self,
        *,
        ids=None,
        where=None,
        where_document=None,
        limit=None,
        offset=None,
        include=None,
    ) -> GetResult:
        _validate_where(where)
        _validate_where(where_document)

        spec = _IncludeSpec.resolve(include, default_distances=False)
        chroma_include: list[str] = []
        if spec.documents:
            chroma_include.append("documents")
        if spec.metadatas:
            chroma_include.append("metadatas")
        if spec.embeddings:
            chroma_include.append("embeddings")

        kwargs: dict[str, Any] = {"include": chroma_include}
        if ids is not None:
            kwargs["ids"] = ids
        if where is not None:
            kwargs["where"] = where
        if where_document is not None:
            kwargs["where_document"] = where_document
        if limit is not None:
            kwargs["limit"] = limit
        if offset is not None:
            kwargs["offset"] = offset

        raw = self._collection.get(**kwargs)
        out_ids = list(raw.get("ids") or [])
        out_docs = list(raw.get("documents") or []) if spec.documents else []
        out_metas = list(raw.get("metadatas") or []) if spec.metadatas else []
        out_embeds = raw.get("embeddings") if spec.embeddings else None

        # Pad doc/meta lists to match ids so downstream zipping is safe.
        if spec.documents and len(out_docs) < len(out_ids):
            out_docs = out_docs + [""] * (len(out_ids) - len(out_docs))
        if spec.metadatas and len(out_metas) < len(out_ids):
            out_metas = out_metas + [{}] * (len(out_ids) - len(out_metas))

        return GetResult(
            ids=out_ids,
            documents=out_docs,
            metadatas=out_metas,
            embeddings=[list(v) for v in out_embeds] if out_embeds is not None else None,
        )

    def get_exact_embeddings(self, ids: list[str]) -> dict[str, tuple[float, ...]]:
        """Read exact vectors through Chroma's supported collection API.

        ChromaDB intermittently loses its ability to serve a stored row's
        vector while still serving that row's document and metadata, reporting
        ``Error creating hnsw segment reader: Nothing found on disk``. Measured
        on this machine: roughly one occurrence per hundred short two-pass
        ingests. The row is not damaged — a brand new process reads the vector
        without trouble, and so does this process once ChromaDB has genuinely
        released and reopened that palace.

        Waiting cannot fix it, because every retry re-reads the same broken
        view; the caller's bounded retry was measured spending its whole
        twenty-second budget on eighty-plus instant failures. So this method
        reopens the palace once and reads again, which is a recovery from a
        specific, self-reported, proven-recoverable fault — not a blind retry.
        If the reopen is unavailable or does not help, the original error is
        raised exactly as before.
        """
        try:
            return self._exact_embeddings_once(ids)
        except EmbeddingVisibilityError:
            if not self._reopen_palace_view():
                raise
            return self._exact_embeddings_once(ids)

    def _exact_embeddings_once(self, ids: list[str]) -> dict[str, tuple[float, ...]]:
        try:
            result = self.get(ids=ids, include=["embeddings"])
        except Exception as exc:
            message = str(exc)
            if "Nothing found on disk" in message or "Error finding id" in message:
                raise EmbeddingVisibilityError(
                    "Chroma exact embeddings are not yet visible in its vector view"
                ) from exc
            raise
        if result.embeddings is None or len(result.embeddings) != len(result.ids):
            raise EmbeddingVisibilityError("Chroma did not return the requested exact embeddings")
        resolved = {
            item_id: tuple(embedding) for item_id, embedding in zip(result.ids, result.embeddings)
        }
        if set(resolved) != set(ids):
            raise EmbeddingVisibilityError("Chroma exact embedding readback is incomplete")
        return resolved

    def _reopen_palace_view(self) -> bool:
        """Ask the backend to reopen this palace. False when that is not possible."""
        if self._origin is None:
            return False
        backend = self._origin.backend()
        if backend is None:
            return False
        try:
            return backend.reopen_palace_view(self._origin.identity)
        except PalaceIdentityError:
            raise  # the palace opened earlier cannot be verified: refuse, never rebind
        except Exception:
            logger.warning(
                "reopening the palace to recover ChromaDB's vector view failed",
                exc_info=True,
            )
            return False

    def delete(self, *, ids=None, where=None):
        _validate_where(where)
        kwargs: dict[str, Any] = {}
        if ids is not None:
            kwargs["ids"] = ids
        if where is not None:
            kwargs["where"] = where
        self._collection.delete(**kwargs)

    def count(self):
        return self._collection.count()

    @property
    def metadata(self) -> dict:
        """Pass-through to the underlying ChromaDB collection's metadata.

        Used by the searcher to detect legacy palaces that were created
        without ``hnsw:space=cosine`` and therefore silently use L2
        distance, which breaks cosine-based similarity interpretation.
        Returns ``{}`` when metadata is absent so callers can do a plain
        ``.get("hnsw:space")`` without None-checks.
        """
        return self._collection.metadata or {}


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------


# chromadb keeps one "system" per persist directory and finds it by PATH TEXT
# (``SharedSystemClient._identifier_to_system``). A directory replaced under the same
# path would be handed the old system, so its identity and lock would bind to the old
# directory's files. ``_PATH_BOUND_KEYS`` records, per path, which directory identity
# (``PalaceIdentity.key``) the live system was opened for, together with that system, so
# a reopen can tell a replaced directory from the same one. A live system with no record,
# or whose record belongs to another system object, is foreign and is never assumed to match.
_PATH_BOUND_KEYS: dict[str, tuple] = {}
_PATH_BOUND_GUARD = threading.Lock()
_PATH_BOUND_LOCKS: dict[str, Any] = {}
# Paths whose stale system could not be proven torn down: refused until the process restarts.
_POISONED_PATHS: dict[str, str] = {}


def _path_bound_lock(palace_path: str):
    """One lock per palace path: check, evict, construct, verify and record are one step."""
    with _PATH_BOUND_GUARD:
        lock = _PATH_BOUND_LOCKS.get(palace_path)
        if lock is None:
            lock = _PATH_BOUND_LOCKS[palace_path] = threading.RLock()
        return lock


def _record_path_bound_system(palace_path: str, identity: PalaceIdentity) -> None:
    """Record which directory the live system for ``palace_path`` was opened for."""
    from chromadb.api.shared_system_client import SharedSystemClient

    system = SharedSystemClient._identifier_to_system.get(palace_path)
    if system is not None:
        _PATH_BOUND_KEYS[palace_path] = (identity.key, system)


def _capture_for_open(palace) -> PalaceIdentity:
    """Capture a palace's identity for opening, creating a missing directory only when safe.

    A palace that does not exist yet on a filesystem with no inodes is refused BEFORE the
    directory is created: it could not be identified, so it must not be left behind.
    """
    try:
        return capture_palace_identity(palace)
    except FileNotFoundError:
        require_file_ids_under(palace)
        return capture_palace_identity(palace, create=True)


def _open_verified(palace_path: str, identity: PalaceIdentity) -> None:
    """The steps before constructing a client, in one place for ``_client`` and ``make_client``.

    The caller holds the path's mutex. The identity is verified again HERE, inside the mutex
    and before the pre-open pass (which can repair SQLite or quarantine index files): the
    identity checked earlier may have gone stale while the caller waited for the mutex. Then
    a foreign or stale system is refused or evicted, and the pass runs.
    """
    identity.verify()
    _release_path_bound_system(palace_path, identity)
    ChromaBackend._prepare_palace_for_open(palace_path)


def _require_file_id_to_open(identity: PalaceIdentity) -> None:
    """Fail closed: a directory with no inode cannot be told from a replacement.

    The identity key of such a directory is its path text, so a cached client, a handle
    registry entry or a reopen keyed on it would serve whatever directory now has that
    path. Neither a client lookup nor a reopen is served for it; there is no read-only
    fallback to reach from a write path.
    """
    if not identity.has_file_id:
        raise PalaceIdentityError(
            f"palace identity refused: {identity.path} has no stable file identity "
            "(st_ino is 0), so a cached client or a reopen could serve a different "
            "directory than the one named; this filesystem cannot be opened."
        )


def _drop_dead_path_record(palace_path: str) -> None:
    """Forget the record for a path whose system is gone, so no stale key outlives it."""
    from chromadb.api.shared_system_client import SharedSystemClient

    if palace_path not in SharedSystemClient._identifier_to_system:
        _PATH_BOUND_KEYS.pop(palace_path, None)


def _release_path_bound_system(palace_path: str, identity: PalaceIdentity) -> None:
    """Never let a new directory at ``palace_path`` inherit a system built for another one.

    The caller holds the path's lock for the whole open sequence.

    * No live system for the path: nothing to do (a stale record is dropped).
    * A live system recorded for this same directory: shared as before.
    * Any other live system (recorded for a different directory, or with no record at all,
      or recorded for a different system object): foreign. Refuse with
      :class:`PalaceIdentityError` while handles are open on it; otherwise evict it, stop
      it, and verify it is gone before anything is constructed.
    """
    from chromadb.api.shared_system_client import SharedSystemClient

    poisoned = _POISONED_PATHS.get(palace_path)
    if poisoned is not None:
        raise PalaceIdentityError(
            f"palace identity refused: an earlier ChromaDB system for {palace_path} could not "
            f"be torn down ({poisoned}); this path stays refused until the process restarts."
        )
    live = SharedSystemClient._identifier_to_system.get(palace_path)
    if live is None:
        _PATH_BOUND_KEYS.pop(palace_path, None)
        return
    recorded = _PATH_BOUND_KEYS.get(palace_path)
    if recorded is not None and recorded[1] is live and recorded[0] == identity.key:
        return
    references = SharedSystemClient._identifier_to_refcount.get(palace_path, 0)
    if references > 0:
        raise PalaceIdentityError(
            f"palace identity refused: {palace_path} is held open by a ChromaDB system "
            f"that was not opened for this directory ({references} handle(s) still open); "
            "close the old handles (or open a raw client through ChromaBackend.make_client) "
            "before opening it."
        )
    # Tear the system down FIRST and keep its registry entries until teardown is confirmed:
    # an entry that is gone proves nothing about the system. If stop() fails, the system may
    # still hold the directory, so nothing is constructed here now or on a later attempt.
    try:
        live.stop()
    except Exception as exc:
        _POISONED_PATHS[palace_path] = type(exc).__name__
        raise PalaceIdentityError(
            f"palace identity refused: the stale ChromaDB system for {palace_path} could not "
            f"be stopped ({type(exc).__name__}); no new client is built for this path."
        ) from exc
    if SharedSystemClient._identifier_to_system.get(palace_path) is live:
        SharedSystemClient._identifier_to_system.pop(palace_path, None)
        SharedSystemClient._identifier_to_refcount.pop(palace_path, None)
    if palace_path in SharedSystemClient._identifier_to_system:
        _POISONED_PATHS[palace_path] = "still registered after stop"
        raise PalaceIdentityError(
            f"palace identity refused: the stale ChromaDB system for {palace_path} "
            "could not be evicted."
        )
    _PATH_BOUND_KEYS.pop(palace_path, None)


class ChromaBackend(BaseBackend):
    """MemPalace's default ChromaDB backend.

    Maintains two caches:

    * ``self._clients`` — ``identity key -> PersistentClient`` (the key is the opened
      directory's ``(st_dev, st_ino)``, see :mod:`mempalace.palace_identity`) for callers
      using the ``PalaceRef`` / :meth:`get_collection` path.
    * An inode+mtime freshness check absorbed from ``mcp_server._get_client``
      (merged via #757) ensuring a palace rebuild on disk is detected on the
      next :meth:`get_collection` call.
    """

    # Raw ``chromadb.PersistentClient`` objects: ChromaDB shares one system per persist
    # directory, found by path text. A raw client opened outside this backend is a FOREIGN
    # system the backend cannot attribute to a directory, so opening that directory through
    # the backend is refused while the raw client is open. Callers use
    # :meth:`make_client` (it records the client for its directory) or close their raw
    # client before opening through the backend.

    name = "chroma"
    capabilities = frozenset(
        {
            "supports_embeddings_in",
            "supports_embeddings_passthrough",
            "supports_embeddings_out",
            "supports_metadata_filters",
            "supports_contains_fast",
            "local_mode",
        }
    )

    def __init__(self):
        # Every map below is keyed on the opened directory's file identity
        # (PalaceIdentity.key), never on a path string: a directory replaced under the
        # same path gets a new key, so nothing opened for the old directory can be
        # rebound to, or closed through, the new one.
        # identity key -> PersistentClient
        self._clients: dict[Any, Any] = {}
        # identity key -> (inode, mtime) of chroma.sqlite3 when it was opened.
        self._freshness: dict[Any, tuple[int, float]] = {}
        # identity key -> resolved path it was opened at (only to close by path).
        self._key_paths: dict[Any, str] = {}
        # identity key -> the collection handles handed out for it, held weakly
        # so a handle a caller has dropped never keeps a palace alive. Used to
        # re-point live handles after a palace is reopened; see
        # :meth:`reopen_palace_view`.
        self._handles: dict[Any, Any] = {}
        self._closed = False

    @staticmethod
    def _resolve_embedding_function():
        """Return the EF for the user's ``embedding_device`` setting.

        Both ``get_collection`` and ``get_or_create_collection`` must receive
        the EF explicitly — ChromaDB 1.x does not persist it with the
        collection, so a reader that omits the argument silently gets the
        library default and its queries won't match the writer's vectors.
        """
        try:
            from ..embedding import get_embedding_function

            return get_embedding_function()
        except Exception:
            logger.exception("Failed to build embedding function; using chromadb default")
            return None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _db_stat(palace_path: str) -> tuple[int, float]:
        """Return ``(inode, mtime)`` of ``chroma.sqlite3`` or ``(0, 0.0)`` if absent."""
        db_path = os.path.join(palace_path, "chroma.sqlite3")
        try:
            st = os.stat(db_path)
            return (st.st_ino, st.st_mtime)
        except OSError:
            return (0, 0.0)

    @staticmethod
    def _close_client(client: Any) -> None:
        """Release a cached Chroma client through its supported lifecycle API.

        Routes through :func:`mempalace.native_lifecycle.close_chroma_client`
        so a later test/session teardown cannot double-close the same object
        (mempalace#50). The first close still uses the client's public
        ``close()``; later calls are no-ops.
        """
        from chromadb.api.shared_system_client import SharedSystemClient

        from ..native_lifecycle import close_chroma_client

        identifier = getattr(client, "_identifier", None)
        if not isinstance(identifier, str):
            close_chroma_client(client, strict=True)
            return
        # The close and the record cleanup are one step under the path's lock: otherwise
        # another open of this path could construct and record a fresh system between the
        # two, and the cleanup would drop that client's record (its identity would then be
        # treated as foreign on the next open). The lock is reentrant for callers that
        # already hold it.
        with _path_bound_lock(identifier):
            system = SharedSystemClient._identifier_to_system.get(identifier)
            try:
                close_chroma_client(client, strict=True)
            except Exception as exc:
                # ChromaDB drops the last client's registry entry BEFORE calling stop(). If
                # stop() then fails the path looks free (no entry) although the system may
                # still hold the directory, so an empty registry is not proof of teardown:
                # refuse the path until the process restarts, as for a failed eviction.
                if (
                    system is not None
                    and SharedSystemClient._identifier_to_system.get(identifier) is not system
                ):
                    _POISONED_PATHS[identifier] = type(exc).__name__
                raise
            # The last close took the system down: do not keep the stopped system alive
            # in the per-path record. A record for a still-shared system is kept.
            _drop_dead_path_record(identifier)

    def _client(self, palace):
        """Return a cached ``PersistentClient``, rebuilding on inode/mtime change.

        ``palace`` is a :class:`PalaceIdentity` (verified here, never re-resolved) or a
        path string (resolved once, here, into an identity). Everything below uses that
        one identity and its key; the caller's spelling is not looked at again.

        Handles the palace-rebuild case (repair/nuke/purge) by invalidating the
        cache when ``chroma.sqlite3`` changes on disk. Mirrors the semantics of
        ``mcp_server._get_client`` (merged via #757):

        * DB file missing while we hold a cached client → drop the cache so we
          do not serve stale data after a rebuild that has not yet re-created
          the DB.
        * Transition 0 → nonzero stat (DB created after cache) counts as a
          change, so the cached client is replaced with one that sees the DB.
        * FAT/exFAT filesystems return inode 0; we never fire inode comparisons
          when either side is 0 (safe fallback) but still honor mtime.
        * Mtime change uses an epsilon (0.01 s) to tolerate FS timestamp
          granularity without thrashing.

        RELEASING THE CLIENT WE REPLACE (wave 10)
        ChromaDB keeps one shared "system" per folder and reference-counts it:
        every ``PersistentClient(path=…)`` takes a reference and only
        ``close()`` gives one back. This method rebuilds the client after
        essentially every write, because a write moves the database file's
        modification time — measured at three client objects per palace for a
        single two-pass diary ingest. Until now the replaced object was simply
        dropped, so the count only ever climbed and never returned to zero.
        Consequences measured in one process: 120 ChromaDB systems still live
        after 120 short ingests, each holding SQLite handles and in-RAM index
        state, and neither :meth:`close` nor :meth:`reset` able to free any of
        them — the leak recorded in mempalace#41 was therefore only half
        fixed. Closing the replaced client keeps the count balanced so those
        methods work as documented.

        Removing the mtime trigger was tried and measured, and it is NOT the
        right change: with one client per palace the unrelated ChromaDB fault
        described on :meth:`get_exact_embeddings` got more frequent, not less
        (11 failures in 300 double-ingests, against 4 in 260 with the trigger
        left in place).
        """
        if self._closed:
            from .base import BackendClosedError  # late import avoids cycles at module load

            raise BackendClosedError("ChromaBackend has been closed")

        if isinstance(palace, PalaceIdentity):
            identity = palace.verify()  # refuse rather than open a directory that moved
        else:
            identity = _capture_for_open(palace)
        _require_file_id_to_open(identity)
        palace_path, key = identity.path, identity.key
        # Cache selection, removal of a superseded client, the check, the eviction, the
        # construction, the verification and the record are ONE step per palace path: two
        # callers of one backend cannot both miss and build, and no other open of this path
        # interleaves with it.
        with _path_bound_lock(palace_path):
            # Re-verify inside the mutex, BEFORE the pre-open pass: the pass can repair SQLite
            # or quarantine index files, and the identity checked above may have gone stale
            # while this caller waited for the mutex.
            identity.verify()
            cached = self._clients.get(key)
            cached_inode, cached_mtime = self._freshness.get(key, (0, 0.0))
            current_inode, current_mtime = self._db_stat(palace_path)

            superseded = None
            db_path = os.path.join(palace_path, "chroma.sqlite3")
            # DB was present when cache was built but is now missing → invalidate.
            if cached is not None and not os.path.isfile(db_path):
                superseded = self._clients.pop(key, None)
                self._freshness.pop(key, None)
                self._key_paths.pop(key, None)
                cached = None
                cached_inode, cached_mtime = 0, 0.0

            inode_changed = (
                current_inode != 0 and cached_inode != 0 and current_inode != cached_inode
            )
            # Transition from no-stat (0.0) to a real stat counts as a change so we
            # pick up a DB that was created after the cache was built.
            mtime_appeared = cached_mtime == 0.0 and current_mtime != 0.0
            mtime_changed = (
                current_mtime != 0.0
                and cached_mtime != 0.0
                and abs(current_mtime - cached_mtime) > 0.01
            )

            if cached is not None and (inode_changed or mtime_changed or mtime_appeared):
                superseded = self._clients.pop(key, None)
                self._freshness.pop(key, None)
                cached = None

            if cached is None:
                try:
                    _open_verified(palace_path, identity)
                    opened = chromadb.PersistentClient(path=palace_path)
                    try:
                        identity.verify()  # the directory must still be the one just opened
                    except BaseException:
                        self._release_superseded_client(opened)
                        raise
                    self._clients[key] = opened
                    self._key_paths[key] = palace_path
                    _record_path_bound_system(palace_path, identity)
                except BaseException:
                    # Any failure before the replacement is installed gives back the client
                    # it would have replaced, clears the key-path entry and leaves no record
                    # for a system that is gone. Nothing leaks.
                    self._release_superseded_client(superseded)
                    self._key_paths.pop(key, None)
                    _drop_dead_path_record(palace_path)
                    raise
                cached = opened
                # Re-stat after the client constructor runs: chromadb creates
                # chroma.sqlite3 lazily, so the stat captured before the call
                # may still be (0, 0.0) on first open.
                self._freshness[key] = self._db_stat(palace_path)

            # Give the superseded client's ChromaDB reference back, but only AFTER
            # the replacement has taken its own. Closing first would drop the
            # folder's reference count to zero, and ChromaDB would tear the shared
            # system down under any collection object a caller is still holding —
            # observed directly as
            # "'RustBindingsAPI' object has no attribute 'bindings'".
            self._release_superseded_client(superseded)
        return cached

    @staticmethod
    def _release_superseded_client(client: Any) -> None:
        """Hand one replaced client's ChromaDB reference back, best effort.

        Never raises: a failure here must not turn a successful palace open
        into an error, and the caller already holds a working client.
        """
        if client is None:
            return
        try:
            ChromaBackend._close_client(client)
        except Exception:
            logger.debug("releasing a superseded Chroma client failed", exc_info=True)

    # ------------------------------------------------------------------
    # Public static helpers (legacy; prefer :meth:`get_collection`)
    # ------------------------------------------------------------------

    # Per-process record of palaces that have already had quarantine_stale_hnsw
    # invoked at least once. The proactive drift check is a *cold-start*
    # protection — it catches HNSW segments that arrived stale relative to
    # ``chroma.sqlite3`` (e.g. cross-machine replication, partial restore,
    # crashed-mid-write). Once a long-running process has opened the palace
    # cleanly, re-firing on every reconnect is a *runtime thrash*: the
    # daemon's own writes bump sqlite mtime but HNSW flushes batch on
    # chromadb's internal cadence, so the mtime gap naturally exceeds the
    # threshold under steady write load even though nothing is corrupt.
    # Real runtime drift is still handled — palace-daemon's ``_auto_repair``
    # calls :func:`quarantine_stale_hnsw` directly on observed HNSW errors,
    # which bypasses this gate.
    #
    # Thread-safety: this set is mutated without a lock. Two concurrent
    # ``make_client()`` calls for the same palace can both pass the
    # membership check and both invoke ``quarantine_stale_hnsw``. That's
    # safe because the function is idempotent (mtime check + timestamped
    # rename of distinct directories), so the worst-case race produces
    # one redundant rename attempt that no-ops. Idempotency is the
    # safety property; locking would add cost without correctness gain.
    _quarantined_paths: set[str] = set()

    @staticmethod
    def _prepare_palace_for_open(palace_path: str) -> None:
        """Run the pre-open safety pass shared by :meth:`make_client` and
        :meth:`_client`.

        Two steps, both required before constructing a ``PersistentClient``:

        1. ``_fix_blob_seq_ids`` — repairs the BLOB seq_id quirk that bites
           certain chromadb migrations.
        2. ``quarantine_stale_hnsw`` — gated by :attr:`_quarantined_paths` so
           it fires once per palace per process. This is the SIGSEGV
           prevention path for stale HNSW segments (see #1121, #1132, #1263);
           wiring it through this helper means CLI mining, search, repair,
           and status all benefit, not just the legacy ``make_client``
           callers.

        Idempotent: safe to call from any code path that is about to open or
        re-open a palace. The ``_quarantined_paths`` gate prevents thrash on
        hot paths (e.g. ``_client()`` is called on every backend operation).
        """
        _fix_blob_seq_ids(palace_path)
        if palace_path not in ChromaBackend._quarantined_paths:
            quarantine_stale_hnsw(palace_path)
            ChromaBackend._quarantined_paths.add(palace_path)

    @staticmethod
    def make_client(palace_path: str):
        """Create a fresh ``PersistentClient`` (fixes BLOB seq_ids first).

        Deprecated-ish: exposed for legacy long-lived callers that manage their
        own client cache. New code should obtain a collection through
        :meth:`get_collection` which manages caching internally.

        Quarantines stale HNSW segments **once per palace per process**. See
        :attr:`_quarantined_paths` for the rationale (cold-start protection
        vs. runtime thrash on steady-write daemons).
        """
        identity = _capture_for_open(palace_path)
        _require_file_id_to_open(identity)
        palace_path = identity.path
        # Same single step as ``_client``: a client built here is recorded for its directory,
        # so the backend can tell it from a foreign system and shares it.
        with _path_bound_lock(palace_path):
            _open_verified(palace_path, identity)
            client = chromadb.PersistentClient(path=palace_path)
            try:
                identity.verify()
            except PalaceIdentityError:
                ChromaBackend._close_client(client)
                _drop_dead_path_record(palace_path)
                raise
            _record_path_bound_system(palace_path, identity)
        return client

    @staticmethod
    def backend_version() -> str:
        """Return the installed chromadb package version string."""
        return chromadb.__version__

    # ------------------------------------------------------------------
    # BaseBackend surface
    # ------------------------------------------------------------------

    def get_collection(
        self,
        *args,
        **kwargs,
    ) -> ChromaCollection:
        """Obtain a collection for a palace.

        Supports two calling conventions during the RFC 001 transition:

        * New (preferred): ``get_collection(palace=PalaceRef, collection_name=...,
          create=False, options=None)``.
        * Legacy: ``get_collection(palace_path, collection_name, create=False)``
          — still used by callers not yet migrated.
        """
        palace_ref, collection_name, create, options = _normalize_get_collection_args(args, kwargs)

        requested_path = palace_ref.local_path
        if requested_path is None:
            raise PalaceNotFoundError("ChromaBackend requires PalaceRef.local_path")
        # Resolve once, here, into one verified identity. The client lookup, the handle
        # registry, the origin and (through the origin) a reopen and the write lock all
        # carry this identity, so a chdir or a retargeted symlink cannot move any of them.
        # A caller that already holds an identity (an offline writer under its lock) passes
        # it: it is verified here, never derived again from a path.
        if isinstance(requested_path, PalaceIdentity):
            identity = requested_path.verify()  # refuses a directory that was replaced
            requested_path = identity.path
        else:
            try:
                identity = (
                    _capture_for_open(requested_path)
                    if create
                    else capture_palace_identity(requested_path)
                )
            except (FileNotFoundError, NotADirectoryError) as exc:
                raise PalaceNotFoundError(exc.filename or os.fspath(requested_path)) from exc
        palace_path = identity.path

        if create:
            # Refuse a directory that cannot be opened BEFORE changing its mode: a refused
            # call must not change who else can read an existing directory.
            _require_file_id_to_open(identity)
            try:
                os.chmod(palace_path, 0o700)
            except (OSError, NotImplementedError):
                pass

        client = self._client(identity)
        hnsw_space = "cosine"
        if options and isinstance(options, dict):
            hnsw_space = options.get("hnsw_space", hnsw_space)

        ef = self._resolve_embedding_function()
        ef_kwargs = {"embedding_function": ef} if ef is not None else {}

        if create:
            try:
                collection = client.get_collection(collection_name, **ef_kwargs)
            except (_ChromaNotFoundError, _ChromaInvalidCollectionError):
                collection = client.create_collection(
                    collection_name,
                    metadata={
                        "hnsw:space": hnsw_space,
                        "hnsw:num_threads": 1,
                        **_HNSW_BLOAT_GUARD,
                    },
                    **ef_kwargs,
                )
        else:
            collection = client.get_collection(collection_name, **ef_kwargs)
        _pin_hnsw_threads(collection)
        handle = ChromaCollection(
            collection,
            origin=_CollectionOrigin(
                backend=weakref.ref(self),
                identity=identity,
                collection_name=collection_name,
                ef_kwargs=ef_kwargs,
                requested_path=os.fspath(requested_path),
            ),
        )
        self._handles.setdefault(identity.key, weakref.WeakSet()).add(handle)
        return handle

    def reopen_palace_view(self, palace) -> bool:
        """Close and reopen one palace, re-pointing every live handle at it.

        ``palace`` is the :class:`PalaceIdentity` a collection was opened on, or a path
        string (resolved once, here). An identity that no longer verifies is refused with
        :class:`PalaceIdentityError` before anything is closed: a palace is never rebound
        to a directory other than the one that was opened. Only the client and handles
        registered under this identity's key are touched, so a stale identity cannot reach
        entries opened for a directory that replaced its own.

        This exists for one measured ChromaDB fault: a live palace that can
        still read a row's document and metadata but has lost the ability to
        read that row's vector, reporting ``Error creating hnsw segment reader:
        Nothing found on disk``. The stored data is intact — reopening the
        palace restores the read, as does a brand new process.

        Every collection handle this backend gave out for the palace is
        re-pointed at the reopened palace before this returns, so a caller
        holding several handles (drawers and closets, say) does not end up with
        one working handle and one attached to a palace ChromaDB has shut down.

        Returns True when the palace was reopened. False when the backend is
        closed or the palace has no cached client to release, in which case the
        caller should surface its original error rather than pretend to recover.
        """
        if self._closed:
            return False
        if isinstance(palace, PalaceIdentity):
            identity = palace.verify()
        else:
            try:
                identity = capture_palace_identity(palace)
            except OSError:
                return False  # no such palace directory: nothing cached to reopen
        _require_file_id_to_open(identity)
        if identity.key not in self._clients:
            return False
        self._drop_client(identity.key)
        client = self._client(identity)
        for handle in list(self._handles.get(identity.key, ())):
            try:
                handle._rebind(client, identity)
            except Exception:
                logger.warning(
                    "could not re-point a collection handle after reopening a palace",
                    exc_info=True,
                )
        logger.info("reopened a palace to recover ChromaDB's vector view")
        return True

    def close_palace(self, palace) -> None:
        """Close cached handles for ``palace``.

        Accepts a ``PalaceRef``, a :class:`PalaceIdentity` or a legacy path str. An identity
        closes only the client opened for its own directory, never one opened for a
        directory that later took its place. A path closes the client of the directory it
        names now, and any client that was opened at that resolved path.
        """
        path = palace.local_path if isinstance(palace, PalaceRef) else palace
        if path is None:
            return
        if isinstance(path, PalaceIdentity):
            self._drop_client(path.key)
            return
        try:
            identity = capture_palace_identity(path)
        except OSError:
            identity = None
        target = resolve_palace_path(path)
        keys = {k for k, opened_at in self._key_paths.items() if opened_at == target}
        if identity is not None:
            keys.add(identity.key)
        for key in keys:
            self._drop_client(key)

    def _drop_client(self, key) -> None:
        client = self._clients.pop(key, None)
        self._freshness.pop(key, None)
        self._key_paths.pop(key, None)
        if client is not None:
            self._close_client(client)

    def close(self) -> None:
        clients = tuple({id(client): client for client in self._clients.values()}.values())
        self._clients.clear()
        self._freshness.clear()
        self._key_paths.clear()
        self._handles.clear()
        self._closed = True
        for client in clients:
            self._close_client(client)

    def reset(self) -> None:
        """Close and drop every cached client without permanently closing the backend.

        Unlike :meth:`close`, this does **not** set ``self._closed`` — a
        subsequent :meth:`_client` call rebuilds a fresh ``PersistentClient``
        on demand instead of raising ``BackendClosedError``. This is the
        entry point long-lived callers (notably the test suite's autouse
        fixture) use to drop leaked state between units of work without
        retiring the backend instance itself.

        mempalace#41 measured a full test-suite run ending with 110 live
        ``PersistentClient`` objects held in ``self._clients`` because
        nothing ever called :meth:`close_palace` or :meth:`close` between
        tests — each cached client (and its SQLite handle plus in-RAM HNSW
        segments) outlived the test that created it for the rest of the
        session.
        """
        clients = tuple({id(client): client for client in self._clients.values()}.values())
        self._clients.clear()
        self._freshness.clear()
        self._key_paths.clear()
        self._handles.clear()
        for client in clients:
            self._close_client(client)

    def health(self, palace: Optional[PalaceRef] = None) -> HealthStatus:
        if self._closed:
            return HealthStatus.unhealthy("backend closed")
        return HealthStatus.healthy()

    @classmethod
    def detect(cls, path: str) -> bool:
        return os.path.isfile(os.path.join(path, "chroma.sqlite3"))

    # ------------------------------------------------------------------
    # Legacy (pre-RFC 001) surface — retained while callers migrate.
    # ------------------------------------------------------------------

    def get_or_create_collection(self, palace_path: str, collection_name: str) -> ChromaCollection:
        """Legacy shim for ``get_collection(..., create=True)`` by path string."""
        return self.get_collection(palace_path, collection_name, create=True)

    def delete_collection(self, palace_path: str, collection_name: str) -> None:
        """Delete ``collection_name`` from the palace at ``palace_path``."""
        self._client(palace_path).delete_collection(collection_name)

    def create_collection(
        self, palace_path: str, collection_name: str, hnsw_space: str = "cosine"
    ) -> ChromaCollection:
        """Create (not get-or-create) ``collection_name`` with the given HNSW space."""
        ef = self._resolve_embedding_function()
        ef_kwargs = {"embedding_function": ef} if ef is not None else {}
        collection = self._client(palace_path).create_collection(
            collection_name,
            metadata={
                "hnsw:space": hnsw_space,
                "hnsw:num_threads": 1,
                **_HNSW_BLOAT_GUARD,
            },
            **ef_kwargs,
        )
        return ChromaCollection(collection)


def _normalize_get_collection_args(args, kwargs):
    """Unify legacy positional ``(palace_path, collection_name, create)`` calls
    with the new kwargs-only ``(palace=PalaceRef, collection_name=..., create=...)``.

    Returns ``(PalaceRef, collection_name, create, options)``.
    """
    # New-style: palace= kwarg with a PalaceRef (spec path).
    if "palace" in kwargs:
        palace_ref = kwargs.pop("palace")
        if not isinstance(palace_ref, PalaceRef):
            raise TypeError("palace= must be a PalaceRef instance")
        collection_name = kwargs.pop("collection_name")
        create = kwargs.pop("create", False)
        options = kwargs.pop("options", None)
        if kwargs:
            raise TypeError(f"unexpected kwargs: {sorted(kwargs)}")
        if args:
            raise TypeError("positional args not allowed with palace= kwarg")
        return palace_ref, collection_name, create, options

    # Legacy: first positional is a path string.
    if args:
        palace_path = args[0]
        rest = list(args[1:])
        collection_name = kwargs.pop("collection_name", None) or (rest.pop(0) if rest else None)
        if collection_name is None:
            raise TypeError("collection_name is required")
        create = kwargs.pop("create", False)
        if rest:
            create = rest.pop(0)
        if rest:
            raise TypeError(f"unexpected positional args: {rest!r}")
        if kwargs:
            raise TypeError(f"unexpected kwargs: {sorted(kwargs)}")
        return (
            PalaceRef(id=palace_path, local_path=palace_path),
            collection_name,
            bool(create),
            None,
        )

    # Legacy kwargs-only (palace_path=..., collection_name=..., create=...)
    if "palace_path" in kwargs:
        palace_path = kwargs.pop("palace_path")
        collection_name = kwargs.pop("collection_name")
        create = kwargs.pop("create", False)
        if kwargs:
            raise TypeError(f"unexpected kwargs: {sorted(kwargs)}")
        return (
            PalaceRef(id=palace_path, local_path=palace_path),
            collection_name,
            bool(create),
            None,
        )

    raise TypeError("get_collection requires palace= or a positional palace_path")
