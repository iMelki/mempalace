#!/usr/bin/env python3
"""
convo_miner.py — Mine conversations into the palace.

Ingests chat exports (Claude Code, ChatGPT, Slack, plain text transcripts).
Normalizes format, chunks by exchange pair (Q+A = one unit), files to palace.

Same palace as project mining. Different ingest strategy.

Merged pipeline: the fork's receipt-managed writer (snapshot, purge, rollback,
verified-receipt reuse) stays authoritative for every mutating run. Upstream's
drawer ids (v3 recipe), metadata provenance (id_recipe, chunker version,
source_mtime, transforms, encoding, source_dir_ino, authored_at, entities),
scan guards, subagent skipping, per-file failure accounting, yield points,
AAAK cleanup, hallways and the post-mine FTS5 check are layered on top.
Upstream's ``write_file_drawers`` is not used for managed writes: it would
bypass the receipts.
"""

import hashlib
import json
import logging
import os
import re
import stat
import sys
from collections import defaultdict
from contextlib import nullcontext
from pathlib import Path
from typing import Optional

from chromadb.errors import NotFoundError as _ChromaNotFoundError

from .backends import PalaceNotFoundError
from .conversation_chunking import (
    CONVERSATION_CHUNK_BUDGET_METHOD,
    CONVERSATION_CHUNK_METADATA_FIELDS,
    CONVERSATION_CHUNK_SCHEMA_VERSION,
    chunk_conversation_units,
    conversation_units_text,
    privacy_safe_identity,
)
from .entities import entities_metadata
from .fsio import decode_source, encoding_metadata, open_source_file
from .ids import (
    ID_RECIPE,
    make_convo_drawer_id,
    make_convo_sentinel_id,
    make_exchange_drawer_id,
)
from .normalize import (
    UnparsedCodexTranscriptError,
    normalize,
    normalize_conversations_with_mtime,
    recording_transforms,
    resolve_chatgpt_normalization_policy,
    try_chatgpt_conversation_units,
)
from .palace import (
    CHUNKER_VERSIONS,
    CONVO_CHUNKER_VERSION,
    MINE_ABORTS,
    NORMALIZE_VERSION,
    SKIP_DIRS,
    MineAlreadyRunning,
    _validate_palace_fts5_after_mine,
    drawers_removed,
    file_already_mined,
    get_closets_collection,
    get_collection,
    mine_lock,
    mine_palace_lock,
    mine_yield_point,
    open_aaak_collection,
    palace_write_serial,
    prefetch_mined_set,
    print_files_failed,
    raise_if_files_failed,
    write_file_drawers,
)
from .receipt_verifier import ReceiptVerificationError, verify_receipt
from .source_identity import identity_metadata, source_directory_identity
from .timeutil import parse_timestamp, utc_now_iso
from .write_receipts import (
    ManagedRunIdentity,
    ReceiptError,
    ReceiptStore,
    SourceWriteReceiptSession,
    canonical_source_locator,
    complete_reused_receipt,
    managed_write_scope,
    purge_managed_source_snapshot,
    require_managed_receipts,
    rollback_managed_source_rows,
    sha256_bytes,
    snapshot_managed_source_rows,
    write_receipted_collection_batch,
)

logger = logging.getLogger(__name__)

# Cached hall keywords — avoids re-reading config per drawer
_HALL_KEYWORDS_CACHE = None


def _detect_hall_cached(content: str) -> str:
    """Route content to a hall using cached keywords. Same logic as miner.detect_hall."""
    global _HALL_KEYWORDS_CACHE
    if _HALL_KEYWORDS_CACHE is None:
        from .config import MempalaceConfig

        _HALL_KEYWORDS_CACHE = MempalaceConfig().hall_keywords
    content_lower = content[:3000].lower()
    scores = {}
    for hall, keywords in _HALL_KEYWORDS_CACHE.items():
        score = sum(1 for kw in keywords if kw in content_lower)
        if score > 0:
            scores[hall] = score
    return max(scores, key=scores.get) if scores else "general"


def file_conversation_exchange(
    collection,
    *,
    wing: str,
    room: str,
    text: str,
    source_file: str,
    agent: str,
    authored_at: Optional[str] = None,
    extra_metadata: Optional[dict] = None,
) -> Optional[str]:
    """File one verbatim conversation exchange as a single drawer.

    Canonical write path for live agent integrations (e.g. Hermes) and
    their backfills — both must route here so routing, normalization,
    and metadata conventions stay identical between live and historical
    ingest. Builds the same metadata the convo miner writes so hallway
    traversal, entity search, and since/before date filters see
    integration drawers exactly like mined ones.

    ``wing`` and ``room`` are validated with the same ``sanitize_name``
    rules the MCP write tools apply, but a failed name falls back
    (``wing_general`` / ``conversations``) instead of erroring: this
    path files *live* turns, and dropping a turn over a config typo
    would break the verbatim / 100%-recall promise. The fallback is
    logged at warning level so the misconfiguration is visible.

    ``extra_metadata`` lets callers append integration-specific fields
    (e.g. ``source`` / ``session_id``); keys that collide with the
    canonical fields are ignored, so it cannot be used to overwrite or
    drop them. Returns the drawer id, or None when ``text`` is empty
    after stripping.
    """
    from .config import sanitize_name

    text = (text or "").strip()
    if not text:
        return None
    try:
        wing = sanitize_name(wing, "wing")
    except ValueError:
        logger.warning(
            "file_conversation_exchange: invalid wing %r — filing under wing_general", wing
        )
        wing = "wing_general"
    try:
        room = sanitize_name(room, "room")
    except ValueError:
        logger.warning(
            "file_conversation_exchange: invalid room %r — filing under conversations", room
        )
        room = "conversations"
    filed_at = utc_now_iso()
    drawer_id = make_exchange_drawer_id(wing, room, source_file, filed_at, text)
    metadata = {
        "wing": wing,
        "room": room,
        "hall": _detect_hall_cached(text),
        "source_file": source_file,
        "chunk_index": 0,
        "added_by": agent,
        "filed_at": filed_at,
        "entities": entities_metadata(text),
        "authored_at": authored_at if authored_at is not None else filed_at,
        "ingest_mode": "convos",
        "extract_mode": "exchange",
        "normalize_version": NORMALIZE_VERSION,
        # Not produced by the chunker. Stamped so the version checks treat a
        # live row exactly as they did before the field existed; the separate
        # source_mtime rule is unchanged.
        "convo_chunker_version": CONVO_CHUNKER_VERSION,
        "id_recipe": ID_RECIPE,
        # Same directory identity a mined drawer carries, so ``sync`` decides
        # a live exchange and a historical one by the same rule.
        **identity_metadata(source_file),
    }
    if extra_metadata:
        for key, value in extra_metadata.items():
            metadata.setdefault(key, value)
    collection.upsert(ids=[drawer_id], documents=[text], metadatas=[metadata])
    return drawer_id


# File types that might contain conversations
CONVO_EXTENSIONS = {
    ".txt",
    ".md",
    ".json",
    ".jsonl",
}

# Directories inside conversation sources that never hold conversations.
# ``tool-results``: Claude Code pages large tool outputs to
# ``<session>/tool-results/*.txt`` inside ``~/.claude/projects/<slug>/``.
# They are raw machine dumps referenced from the transcript JSONL — mining
# them stores megabytes of command output as "memories" (field measurement:
# 12.8k drawers from tool-results files on one palace; a single file
# produced 3.6k). Extends the generic SKIP_DIRS set for the convo scanner
# only — project mining semantics are unchanged.
CONVO_SKIP_DIRS = SKIP_DIRS | {"tool-results"}

MIN_CHUNK_SIZE = 30
CHUNK_SIZE = 800  # chars per drawer — align with miner.py
_LINE_GROUP_SIZE = 25  # lines per fallback group when no paragraph breaks
_LINE_FALLBACK_MIN_NEWLINES = 20  # trigger line-group fallback above this newline count
DRAWER_UPSERT_BATCH_SIZE = 1000
MAX_FILE_SIZE = 500 * 1024 * 1024  # 500 MB — skip files larger than this.
# Matches miner.py at 500 MB. Long Claude Code sessions, multi-year
# ChatGPT exports, and lifetime Slack dumps routinely exceed 10 MB; the
# cap at that level silently dropped them with `continue`. Per-drawer
# size is bounded by CHUNK_SIZE, but larger source files still produce
# more drawers and therefore more embedding/storage work — and content
# is normalized and loaded fully into memory before chunking, so memory
# use also scales with source size.


def _path_within_root(path: Path, root: Path) -> bool:
    try:
        path.expanduser().resolve().relative_to(root.expanduser().resolve())
        return True
    except (OSError, ValueError):
        return False


def _is_regular_source_file(filepath: Path, root: Path) -> bool:
    if not _path_within_root(filepath, root):
        return False
    try:
        fd, st = open_source_file(filepath)
    except OSError:
        return False
    os.close(fd)
    return st.st_size <= MAX_FILE_SIZE


def _register_file(
    collection,
    source_file: str,
    wing: str,
    agent: str,
    extract_mode: str = "exchange",
    source_mtime: Optional[float] = None,
    receipt: SourceWriteReceiptSession = None,
):
    """Write a sentinel so file_already_mined() returns True for 0-chunk files.

    Without this, files that normalize to nothing or produce zero chunks are
    re-read and re-processed on every mine run because nothing was written to
    ChromaDB on the first pass.

    Stamps source_mtime like every real drawer does, so a file that later
    grows past the min-chunk-size floor is detected as changed on the next
    mine instead of being skipped forever by this sentinel. A managed run
    (``receipt``) writes the sentinel through its receipt.
    """
    if source_mtime is None:
        try:
            source_mtime = os.path.getmtime(source_file)
        except OSError:
            source_mtime = None
    sentinel_id = make_convo_sentinel_id(source_file, extract_mode)
    metadata = {
        "wing": wing,
        "room": "_registry",
        "source_file": source_file,
        "added_by": agent,
        "filed_at": utc_now_iso(),
        "ingest_mode": "registry",
        "extract_mode": extract_mode,
        "normalize_version": NORMALIZE_VERSION,
        "id_recipe": ID_RECIPE,
    }
    if extract_mode in CHUNKER_VERSIONS:
        key, version = CHUNKER_VERSIONS[extract_mode]
        metadata[key] = version
    if source_mtime is not None:
        metadata["source_mtime"] = round(float(source_mtime), 6)
    batch = {
        "documents": [f"[registry] {source_file}"],
        "ids": [sentinel_id],
        "metadatas": [metadata],
    }
    if receipt is None:
        collection.upsert(**batch)
    else:
        write_receipted_collection_batch(
            collection,
            "upsert",
            batch,
            session=receipt,
            source_file=source_file,
            kind="sentinel",
            local_path=True,
        )
    return sentinel_id


# =============================================================================
# CHUNKING — exchange pairs for conversations
# =============================================================================


def chunk_exchanges(
    content: str,
    chunk_size: int = None,
    min_chunk_size: int = None,
) -> list:
    """
    Chunk by exchange pair: one > turn + AI response = one unit.
    Falls back to paragraph chunking if no > markers.

    Merged chunker: upstream's unit rules (text before the first turn is its
    own unit, a ``---`` rule stays inside its response, a unit at or below
    ``min_chunk_size`` joins the previous drawer when that still fits, short
    content is filed rather than dropped, paragraph and line-group fallback)
    applied to the fork's exact ordered slices, so the drawers concatenate
    back to the source text byte for byte (the receipts bind it). A unit's
    trailing newlines stay with it instead of being trimmed.

    Optional params override module-level defaults when provided. A
    non-positive ``chunk_size`` or a negative ``min_chunk_size`` raises
    ``ValueError``.
    """
    if chunk_size is None:
        chunk_size = CHUNK_SIZE
    if min_chunk_size is None:
        min_chunk_size = MIN_CHUNK_SIZE
    if chunk_size <= 0:
        raise ValueError(f"chunk_size must be > 0, got {chunk_size}")
    if min_chunk_size < 0:
        raise ValueError(f"min_chunk_size must be >= 0, got {min_chunk_size}")
    if not content.strip():
        return []

    lines = content.splitlines(keepends=True)
    quote_lines = sum(1 for line in lines if line.strip().startswith(">"))

    if quote_lines >= 3:
        return _chunk_by_exchange(lines, chunk_size, min_chunk_size)
    return _chunk_by_paragraph(content, chunk_size, min_chunk_size)


def _emit_units(chunks: list, units: list, chunk_size: int, min_chunk_size: int) -> list:
    """Emit exact source units in order; every byte lands in some drawer.

    A whitespace-only unit is carried into the next unit (or, at the end,
    onto the last drawer when it fits). A unit whose stripped length is at
    or below ``min_chunk_size`` joins the previous drawer when that still
    fits in ``chunk_size``; otherwise it becomes its own drawer.
    """
    pending = ""
    for unit in units:
        unit = pending + unit
        pending = ""
        if not unit.strip():
            pending = unit
            continue
        if chunks and len(unit.strip()) <= min_chunk_size:
            merged = chunks[-1]["content"] + unit
            if len(merged) <= chunk_size:
                chunks[-1]["content"] = merged
                continue
        for piece in _split_bounded(unit, chunk_size):
            chunks.append({"content": piece, "chunk_index": len(chunks)})
    if pending:
        if chunks and len(chunks[-1]["content"]) + len(pending) <= chunk_size:
            chunks[-1]["content"] += pending
        else:
            for piece in _split_bounded(pending, chunk_size):
                chunks.append({"content": piece, "chunk_index": len(chunks)})
    return chunks


def _chunk_by_exchange(lines: list, chunk_size: int, min_chunk_size: int = 0) -> list:
    """One user turn (>) + the AI response that follows = one unit.

    Text before the first user turn is its own unit, and a response runs
    until the next user turn, so a ``---`` rule inside it stays with it.
    Units keep every source byte, blank lines included.
    """
    units = []
    segment = []
    for line in lines:
        if line.strip().startswith(">") and segment:
            units.append("".join(segment))
            segment = []
        segment.append(line)
    if segment:
        units.append("".join(segment))
    return _emit_units([], units, chunk_size, min_chunk_size)


def _emit_bounded(
    chunks: list,
    content: str,
    chunk_size: int,
    min_chunk_size: int = 0,
    joiner: str = "\n",
) -> None:
    """Append ``content`` as one or more drawers, none exceeding ``chunk_size``.

    Nothing but whitespace is ever dropped. A unit whose stripped length is
    at or below ``min_chunk_size`` is too small to be a useful drawer on its
    own, so it is appended to the previous drawer (joined by ``joiner``)
    when that still fits in ``chunk_size``, and emitted as its own drawer
    otherwise. (Upstream helper; the exact-slice chunkers above use
    :func:`_emit_units`, which passes the source separators through.)
    """
    if not content.strip():
        return
    if len(content.strip()) <= min_chunk_size and chunks:
        merged = chunks[-1]["content"] + joiner + content
        if len(merged) <= chunk_size:
            chunks[-1]["content"] = merged
            return
    for piece in _split_bounded(content, chunk_size):
        chunks.append({"content": piece, "chunk_index": len(chunks)})


def _split_bounded(content: str, chunk_size: int) -> list:
    """Split ``content`` into slices of at most ``chunk_size`` characters.

    The slices concatenate back to exactly ``content``. Each cut lands just
    after the last whitespace in the back half of its window, so words are
    not cut in two; a window with no whitespace there is cut at
    ``chunk_size``. Scanning one window at a time keeps this linear.
    """
    pieces = []
    start = 0
    while len(content) - start > chunk_size:
        limit = start + chunk_size
        floor = start + chunk_size // 2
        cut = max(content.rfind(ws, floor, limit) for ws in (" ", "\n", "\t"))
        cut = cut + 1 if cut != -1 else limit
        pieces.append(content[start:cut])
        start = cut
    pieces.append(content[start:])
    return pieces


def _chunk_by_paragraph(content: str, chunk_size: int, min_chunk_size: int = 0) -> list:
    """Fallback: chunk by paragraph breaks, keeping every source byte.

    Each paragraph keeps the blank lines that follow it. With no paragraph
    breaks and many lines, groups of ``_LINE_GROUP_SIZE`` lines are units.
    """
    parts = re.split(r"(\n[ \t]*\n\s*)", content)
    units = []
    for index in range(0, len(parts), 2):
        unit = parts[index] + (parts[index + 1] if index + 1 < len(parts) else "")
        if unit:
            units.append(unit)
    paragraphs = [unit for unit in units if unit.strip()]
    if len(paragraphs) <= 1 and content.count("\n") > _LINE_FALLBACK_MIN_NEWLINES:
        lines = content.splitlines(keepends=True)
        units = [
            "".join(lines[i : i + _LINE_GROUP_SIZE]) for i in range(0, len(lines), _LINE_GROUP_SIZE)
        ]
    return _emit_units([], units, chunk_size, min_chunk_size)


# =============================================================================
# ROOM DETECTION — topic-based for conversations
# =============================================================================

TOPIC_KEYWORDS = {
    "technical": [
        "code",
        "python",
        "function",
        "bug",
        "error",
        "api",
        "database",
        "server",
        "deploy",
        "git",
        "test",
        "debug",
        "refactor",
    ],
    "architecture": [
        "architecture",
        "design",
        "pattern",
        "structure",
        "schema",
        "interface",
        "module",
        "component",
        "service",
        "layer",
    ],
    "planning": [
        "plan",
        "roadmap",
        "milestone",
        "deadline",
        "priority",
        "sprint",
        "backlog",
        "scope",
        "requirement",
        "spec",
    ],
    "decisions": [
        "decided",
        "chose",
        "picked",
        "switched",
        "migrated",
        "replaced",
        "trade-off",
        "alternative",
        "option",
        "approach",
    ],
    "problems": [
        "problem",
        "issue",
        "broken",
        "failed",
        "crash",
        "stuck",
        "workaround",
        "fix",
        "solved",
        "resolved",
    ],
}


def detect_convo_room(content: str) -> str:
    """Score conversation content against topic keywords."""
    content_lower = content[:3000].lower()
    scores = {}
    for room, keywords in TOPIC_KEYWORDS.items():
        score = sum(1 for kw in keywords if kw in content_lower)
        if score > 0:
            scores[room] = score
    if scores:
        return max(scores, key=scores.get)
    return "general"


# =============================================================================
# PALACE OPERATIONS
# =============================================================================


# =============================================================================
# SCAN FOR CONVERSATION FILES
# =============================================================================


def scan_convos(convo_dir: str, include_subagents: bool = False) -> list:
    """Find all potential conversation files.

    Skips symlinks and oversized files. Each skipped symlink is logged to
    ``sys.stderr`` with a ``  SKIP: <relative-path> (symlink)`` line so the
    caller can tell why an apparent conversation directory yielded no files.

    By default, directories named ``subagents`` are skipped: Claude Code
    records Explore/Plan/Grep subagent transcripts there, and on typical
    workspaces they outnumber main session files by one to two orders of
    magnitude. Pass ``include_subagents=True`` to mine them anyway.

    The match is case-insensitive on the directory name only (``subagents``
    or ``Subagents``), so directories like ``mysubagents`` or
    ``subagentsbackup`` are not affected.
    """
    # A direct conversation file is a valid source. For a file, feed only
    # its basename through the existing directory validation loop.
    requested_path = Path(convo_dir).expanduser()
    single_file = requested_path.is_file()
    convo_path = (requested_path.parent if single_file else requested_path).resolve()
    scan_entries = (
        [(str(convo_path), [], [requested_path.name])] if single_file else os.walk(convo_path)
    )
    files = []
    for root, dirs, filenames in scan_entries:
        dirs[:] = [
            d
            for d in dirs
            if d not in CONVO_SKIP_DIRS and (include_subagents or d.lower() != "subagents")
        ]
        for filename in filenames:
            if filename.endswith(".meta.json"):
                continue
            filepath = Path(root) / filename
            if filepath.suffix.lower() in CONVO_EXTENSIONS:
                # Skip symlinks and oversized files
                if filepath.is_symlink():
                    rel = filepath.relative_to(convo_path).as_posix()
                    try:
                        print(f"  SKIP: {rel} (symlink)", file=sys.stderr)
                    except OSError:
                        pass
                    continue
                # Skip files exceeding size limit, or those whose stat() raises
                # (permission denied, racing delete, broken symlink that
                # survived the earlier is_symlink check). Both branches log
                # to stderr to match the SKIP: (symlink) line above, so no
                # file is dropped here without a word.
                try:
                    file_stat = filepath.stat()
                    # Drop non-regular entries (FIFO, socket, device node)
                    # before any reader touches them — see the matching
                    # gate in ``miner.scan_project``.
                    if not stat.S_ISREG(file_stat.st_mode):
                        print(
                            f"  SKIP: {filepath.name} (not a regular file)",
                            file=sys.stderr,
                        )
                        continue
                    file_size = file_stat.st_size
                    if file_size > MAX_FILE_SIZE:
                        print(
                            f"  SKIP: {filepath.name} ({file_size / (1024 * 1024):.1f} MB)"
                            f" exceeds {MAX_FILE_SIZE // (1024 * 1024)} MB limit",
                            file=sys.stderr,
                        )
                        continue
                except OSError as exc:
                    # Prefer ``exc.strerror`` so the path isn't duplicated in
                    # the output (see the matching comment in
                    # ``miner.scan_project``).
                    print(
                        f"  SKIP: {filepath.name} (stat error: {exc.strerror or exc})",
                        file=sys.stderr,
                    )
                    continue
                if not _is_regular_source_file(filepath, convo_path):
                    continue
                files.append(filepath)
    return files


# =============================================================================
# MINE CONVERSATIONS
# =============================================================================


def _extract_authored_at(filepath):
    """Most-recent message timestamp in a transcript, used as the drawer's authored date.

    Both Claude Code and Codex JSONL transcripts carry a top-level ISO-8601
    ``timestamp`` on each line. We take the max so ``authored_at`` reflects when the
    content was actually written, independent of when it was mined (``filed_at``).
    This restores chronology: a session from days ago keeps its real date even when
    re-mined today, instead of every drawer collapsing to ingest time. Returns None
    for formats without per-line timestamps (e.g. plain ``.md``).
    """
    path = Path(filepath)
    if path.suffix != ".jsonl":
        return None
    latest = None
    latest_instant = None
    try:
        with path.open(encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ts = json.loads(line).get("timestamp")
                except (ValueError, TypeError, AttributeError):
                    continue
                instant = parse_timestamp(ts)
                if instant is not None and (latest_instant is None or instant > latest_instant):
                    latest = ts
                    latest_instant = instant
    except OSError:
        return None
    return latest


def _convo_drawer_id(chunk, wing, room, source_file, extract_mode) -> str:
    """Structured (ChatGPT) units keep the fork's stable logical id; positional
    chunks use upstream's ids v3 recipe."""
    logical_chunk_id = chunk.get("logical_chunk_id")
    if isinstance(logical_chunk_id, str) and logical_chunk_id:
        digest = hashlib.sha256((source_file + logical_chunk_id).encode()).hexdigest()[:24]
        return f"drawer_{wing}_{room}_{digest}"
    return make_convo_drawer_id(wing, room, source_file, extract_mode, chunk["chunk_index"])


def _convo_drawer_metadata(
    chunk,
    *,
    wing,
    room,
    source_file,
    agent,
    filed_at,
    extract_mode,
    authored_at,
    source_mtime,
    transforms,
    source_encoding,
    source_dir_ino,
) -> dict:
    """One conversation drawer's metadata: fork fields plus upstream provenance."""
    metadata = {
        "wing": wing,
        "room": room,
        "hall": _detect_hall_cached(chunk["content"]),
        "source_file": source_file,
        "chunk_index": chunk["chunk_index"],
        "added_by": agent,
        "filed_at": filed_at,
        "entities": entities_metadata(chunk["content"]),
        "authored_at": authored_at if authored_at is not None else filed_at,
        "ingest_mode": "convos",
        "extract_mode": extract_mode,
        "normalize_version": NORMALIZE_VERSION,
        "id_recipe": ID_RECIPE,
    }
    if extract_mode in CHUNKER_VERSIONS:
        key, version = CHUNKER_VERSIONS[extract_mode]
        metadata[key] = version
    if source_mtime is not None:
        metadata["source_mtime"] = round(float(source_mtime), 6)
    if transforms:
        # RFC 002: the transformations a parse that changed the text applied.
        metadata["transforms"] = transforms
    metadata.update(encoding_metadata(source_encoding))
    if source_dir_ino:
        # Which directory this transcript was read from (``sync``).
        metadata["source_dir_ino"] = source_dir_ino
    for field in CONVERSATION_CHUNK_METADATA_FIELDS:
        value = chunk.get(field)
        if isinstance(value, (str, int, float, bool)):
            metadata[field] = value
    return metadata


def _build_convo_drawers(
    chunks,
    room_counts_delta,
    *,
    wing,
    room,
    source_file,
    agent,
    extract_mode,
    authored_at,
    source_mtime,
    transforms,
    source_encoding,
    source_dir_ino,
) -> list:
    """Return ``(drawer_id, document, metadata)`` for each chunk.

    One ``filed_at`` per source file so all transcript drawers share an ingest
    timestamp. Prefer the mtime captured with the read: a fresh stat here can
    observe an append that this pass did not ingest.
    """
    filed_at = utc_now_iso()
    if source_mtime is None:
        try:
            source_mtime = os.path.getmtime(source_file)
        except OSError:
            source_mtime = None
    drawers = []
    for chunk in chunks:
        chunk_room = chunk.get("memory_type", room) if extract_mode == "general" else room
        if extract_mode == "general":
            room_counts_delta[chunk_room] += 1
        metadata = _convo_drawer_metadata(
            chunk,
            wing=wing,
            room=chunk_room,
            source_file=source_file,
            agent=agent,
            filed_at=filed_at,
            extract_mode=extract_mode,
            authored_at=authored_at,
            source_mtime=source_mtime,
            transforms=transforms,
            source_encoding=source_encoding,
            source_dir_ino=source_dir_ino,
        )
        # Upstream completeness marker: the managed writer stamps the file's
        # chunk count like write_file_drawers does for unmanaged writes.
        metadata["chunk_total"] = len(chunks)
        drawer_id = _convo_drawer_id(chunk, wing, chunk_room, source_file, extract_mode)
        drawers.append((drawer_id, chunk["content"], metadata))
    return drawers


def _file_chunks_locked(
    collection,
    source_file,
    chunks,
    wing,
    room,
    agent,
    extract_mode,
    receipt: SourceWriteReceiptSession = None,
    lock_held: bool = False,
    source_aliases: tuple[str, ...] = (),
    *,
    authored_at=None,
    source_dir_ino=None,
    source_mtime: Optional[float] = None,
    transforms: str = "",
    source_encoding: str = "utf-8",
    aaak_col=None,
    palace_path=None,
):
    """Lock the source file, purge stale drawers, and upsert fresh chunks.

    Combines the per-file serialization that prevents concurrent agents from
    duplicating work (via mine_lock) with the normalize-version rebuild
    contract (purge-before-insert so pre-v2 drawers don't survive).

    Returns (drawers_added, room_counts_delta, skipped).
    """
    room_counts_delta: dict = defaultdict(int)
    drawers_added = 0
    source_file = canonical_source_locator(source_file, local_path=True)
    lock_context = nullcontext() if lock_held else mine_lock(os.path.normcase(source_file))
    with lock_context:
        # Re-check after lock — another agent may have just finished this file
        # at the current schema. A stale-version hit here returns False, so we
        # still fall through to the purge+rebuild path below.
        if receipt is None:
            if file_already_mined(
                collection, source_file, check_mtime=True, extract_mode=extract_mode
            ):
                return 0, room_counts_delta, True
            # Unmanaged (receipt-less) callers take upstream's write path:
            # bounded batches marked unfinished until the last one lands,
            # then the stale drawers are dropped (a failed purge raises
            # StaleDrawerPurgeFailed). Managed runs keep the receipt pipeline.
            drawers = _build_convo_drawers(
                chunks,
                room_counts_delta,
                wing=wing,
                room=room,
                source_file=source_file,
                agent=agent,
                extract_mode=extract_mode,
                authored_at=authored_at,
                source_mtime=source_mtime,
                transforms=transforms,
                source_encoding=source_encoding,
                source_dir_ino=source_dir_ino,
            )
            drawers_added = write_file_drawers(
                collection, source_file, drawers, extract_mode=extract_mode, aaak_col=aaak_col
            )
            return drawers_added, room_counts_delta, False
        if _reuse_verified_receipt(
            receipt,
            collection,
            source_file=source_file,
            source_aliases=source_aliases,
        ):
            return 0, room_counts_delta, True

        prior = _current_prior_receipt(receipt)
        if prior is not None:
            _supersede_prior_receipt(receipt, prior)

        mutated = False
        incomplete_purge = False
        snapshot = None
        recovery_path = None
        stage = "snapshot-existing"
        try:
            if receipt is not None:
                receipt.running("snapshotting-existing")
                snapshot = snapshot_managed_source_rows(
                    collection,
                    source_file=source_file,
                    source_identity=receipt.source["identity"],
                    local_path=True,
                    source_aliases=source_aliases,
                )
                recovery_path = receipt.store.prepare_rewrite_recovery(
                    session=receipt,
                    snapshots={"drawers": snapshot},
                    source_file=source_file,
                    local_path=True,
                    source_aliases=source_aliases,
                    previous_receipt=prior,
                )
                receipt.running("recovery-prepared")
                receipt.running("purging-existing")

            # Purge stale drawers first. When the normalize schema bumps,
            # file_already_mined() returned False for pre-v2 drawers — clean
            # them out so the source doesn't end up with mixed old/new drawers.
            stage = "purge-existing-drawers"
            incomplete_purge = True
            purge_managed_source_snapshot(
                collection,
                snapshot,
                recovery_path=recovery_path,
                collection_name="drawers",
                source_file=source_file,
                source_identity=receipt.source["identity"],
                local_path=True,
                source_aliases=source_aliases,
            )
            incomplete_purge = False
            mutated = True

            receipt.running("writing-drawers")
            stage = "write-drawers"
            # Batch chunks into bounded upserts so large transcripts keep most
            # of the embedding speedup without one huge Chroma/SQLite request.
            drawers = _build_convo_drawers(
                chunks,
                room_counts_delta,
                wing=wing,
                room=room,
                source_file=source_file,
                agent=agent,
                extract_mode=extract_mode,
                authored_at=authored_at,
                source_mtime=source_mtime,
                transforms=transforms,
                source_encoding=source_encoding,
                source_dir_ino=source_dir_ino,
            )
            for batch_start in range(0, len(drawers), DRAWER_UPSERT_BATCH_SIZE):
                selected = drawers[batch_start : batch_start + DRAWER_UPSERT_BATCH_SIZE]
                batch = {
                    "documents": [document for _, document, _ in selected],
                    "ids": [drawer_id for drawer_id, _, _ in selected],
                    "metadatas": [metadata for _, _, metadata in selected],
                }
                write_receipted_collection_batch(
                    collection,
                    "upsert",
                    batch,
                    session=receipt,
                    source_file=source_file,
                    local_path=True,
                )
                drawers_added += len(selected)

            if receipt is not None:
                receipt.set_expected(drawers=len(chunks), items=len(receipt.outputs))
                if prior is not None:
                    receipt.record_invalidation(prior, reason="source-rewrite-purge")
                stage = "complete"
                receipt.complete()
                receipt.store.finalize_rewrite_recovery(
                    receipt.source["identity"],
                    receipt.receipt_id,
                    collections={"drawers": collection},
                )
            # Upstream AAAK cleanup, after the drawer change is final: summaries of
            # this source's drawers no longer describe what is filed. Never raises.
            if aaak_col is not None or palace_path:
                drawers_removed(palace_path, aaak_source=source_file, aaak_col=aaak_col)
        except BaseException as exc:
            if receipt is not None and receipt.state not in {"COMPLETE", "ABORT", "FAIL"}:
                if mutated or incomplete_purge:
                    try:
                        rollback_managed_source_rows(
                            collection,
                            snapshot,
                            recovery_path=recovery_path,
                            collection_name="drawers",
                            source_identity=receipt.source["identity"],
                            receipt_id=receipt.receipt_id,
                        )
                        receipt.discard_pending_invalidations()
                        receipt.store.discard_rewrite_recovery(
                            receipt.source["identity"],
                            receipt.receipt_id,
                            collections={"drawers": collection},
                        )
                    except Exception as rollback_exc:
                        error = ReceiptError("managed conversation rollback failed")
                        receipt.fail(error, stage="rollback-existing")
                        raise error from rollback_exc
                if isinstance(exc, Exception):
                    receipt.fail(exc, stage=stage)
            raise
    return drawers_added, room_counts_delta, False


def _reuse_verified_receipt(
    receipt: SourceWriteReceiptSession,
    collection,
    *,
    source_file: str,
    source_aliases: tuple[str, ...] = (),
) -> bool:
    prior = receipt.store.find_current(
        receipt.source["identity"],
        content_hash=receipt.source["content_hash"],
        version_digest=receipt.source["version_hash"],
        config_digest=receipt.run.config_digest,
    )
    if prior is None:
        return False
    try:
        result = verify_receipt(
            prior,
            collection,
            current_source_content_hash=receipt.source["content_hash"],
            store=receipt.store,
        )
    except (ReceiptVerificationError, ValueError):
        return False
    if result.status != "represented":
        return False
    complete_reused_receipt(
        receipt,
        prior,
        collections={"drawers": collection},
        source_file=source_file,
        local_path=True,
        source_aliases=source_aliases,
    )
    return True


def _process_conversation_file(
    *,
    filepath: Path,
    collection,
    wing: str,
    agent: str,
    extract_mode: str,
    dry_run: bool,
    index: int,
    total_files: int,
    receipt_store: ReceiptStore = None,
    receipt_run: ManagedRunIdentity = None,
    chatgpt_all_branches: Optional[bool] = None,
    chatgpt_include_thoughts: Optional[bool] = None,
    **layer_kwargs,
) -> tuple[int, dict, bool]:
    """Lock before reading so a waiting invocation cannot retain stale bytes.

    ``layer_kwargs`` (chunk_size, min_chunk_size, spellcheck, aaak_col,
    palace_path) pass straight to :func:`_process_conversation_file_locked`.
    """
    require_managed_receipts(
        dry_run=dry_run,
        receipt_store=receipt_store,
        receipt_run=receipt_run,
        operation="conversation _process_conversation_file",
    )
    chatgpt_all_branches, chatgpt_include_thoughts = resolve_chatgpt_normalization_policy(
        chatgpt_all_branches,
        chatgpt_include_thoughts,
    )
    raw_source_alias = os.fspath(filepath)
    source_file = canonical_source_locator(filepath, local_path=True)
    managed = not dry_run and receipt_store is not None and receipt_run is not None
    write_scope = (
        managed_write_scope(receipt_store.palace_path, lock_factory=mine_palace_lock)
        if managed
        else nullcontext()
    )
    with write_scope:
        with mine_lock(os.path.normcase(source_file)):
            return _process_conversation_file_locked(
                filepath=Path(source_file),
                collection=collection,
                wing=wing,
                agent=agent,
                extract_mode=extract_mode,
                dry_run=dry_run,
                index=index,
                total_files=total_files,
                receipt_store=receipt_store,
                receipt_run=receipt_run,
                source_aliases=(raw_source_alias,),
                chatgpt_all_branches=chatgpt_all_branches,
                chatgpt_include_thoughts=chatgpt_include_thoughts,
                **layer_kwargs,
            )


def _read_source_bytes_with_mtime(filepath) -> tuple[bytes, Optional[float]]:
    """Read a source's bytes and the mtime from the same open file's fstat."""
    with open(filepath, "rb") as handle:
        try:
            source_mtime: Optional[float] = os.fstat(handle.fileno()).st_mtime
        except OSError:
            source_mtime = None
        return handle.read(), source_mtime


def _process_conversation_file_locked(
    *,
    filepath: Path,
    collection,
    wing: str,
    agent: str,
    extract_mode: str,
    dry_run: bool,
    index: int,
    total_files: int,
    receipt_store: ReceiptStore = None,
    receipt_run: ManagedRunIdentity = None,
    source_aliases: tuple[str, ...] = (),
    chatgpt_all_branches: Optional[bool] = None,
    chatgpt_include_thoughts: Optional[bool] = None,
    chunk_size: Optional[int] = None,
    min_chunk_size: Optional[int] = None,
    spellcheck: bool = False,
    aaak_col=None,
    palace_path=None,
) -> tuple[int, dict, bool]:
    """Process one conversation source and close its receipt terminally."""
    chunk_size = CHUNK_SIZE if chunk_size is None else chunk_size
    min_chunk_size = MIN_CHUNK_SIZE if min_chunk_size is None else min_chunk_size
    require_managed_receipts(
        dry_run=dry_run,
        receipt_store=receipt_store,
        receipt_run=receipt_run,
        operation="conversation _process_conversation_file_locked",
    )
    chatgpt_all_branches, chatgpt_include_thoughts = resolve_chatgpt_normalization_policy(
        chatgpt_all_branches,
        chatgpt_include_thoughts,
    )
    source_file = str(filepath)
    receipt = None
    # Provenance captured with the read (upstream): the mtime comes from the
    # same fstat as the bytes read, so an append after the read is not
    # stamped as already mined.
    try:
        raw_content, source_mtime = _read_source_bytes_with_mtime(filepath)
    except OSError:
        return 0, {}, False
    if len(raw_content) > MAX_FILE_SIZE:
        return 0, {}, False
    authored_at = _extract_authored_at(filepath)
    source_dir_ino = source_directory_identity(filepath)

    if not dry_run and receipt_store is not None and receipt_run is not None:
        source_digest = sha256_bytes(raw_content)
        receipt_store.reconcile_pending_rewrites(
            {"drawers": collection},
            source_identity=receipt_store.source_identity(source_file, local_path=True),
        )
        receipt = receipt_store.begin_source(
            run=receipt_run,
            source_locator=source_file,
            source_content_hash=source_digest,
            source_version_hash=source_digest,
            source_size_bytes=len(raw_content),
            adapter_name="conversations",
            adapter_version=(
                f"{NORMALIZE_VERSION}:conversation-chunk-{CONVERSATION_CHUNK_SCHEMA_VERSION}"
            ),
            local_path=True,
        )
        if _reuse_verified_receipt(
            receipt,
            collection,
            source_file=source_file,
            source_aliases=source_aliases,
        ):
            return 0, {}, True

    try:
        normalize_run = None
        try:
            with recording_transforms(spellcheck=spellcheck) as normalize_run:
                decoded_content, decoded_encoding = decode_source(
                    raw_content, universal_newlines=True
                )
                structured_units = (
                    try_chatgpt_conversation_units(
                        decoded_content,
                        all_branches=chatgpt_all_branches,
                        include_thoughts=chatgpt_include_thoughts,
                    )
                    if extract_mode != "general"
                    else None
                )
                if structured_units:
                    normalize_run.encoding = decoded_encoding
                    content = conversation_units_text(structured_units)
                    source_identity_hash = (
                        receipt.source["identity"]
                        if receipt is not None
                        else privacy_safe_identity(
                            "conversation-source",
                            canonical_source_locator(source_file, local_path=True),
                        )
                    )
                    chunks = chunk_conversation_units(
                        structured_units,
                        source_identity_hash=source_identity_hash,
                        chunk_size=chunk_size,
                        min_chunk_size=min_chunk_size,
                    )
                else:
                    content = normalize(source_file, source_bytes=raw_content)
                    chunks = None
        except Exception as exc:
            if receipt is not None:
                receipt.fail(exc, stage="normalize")
            if isinstance(exc, UnparsedCodexTranscriptError):
                logger.warning("Skipping %s: %s; source remains eligible for retry", filepath, exc)
            if isinstance(exc, (OSError, ValueError)):
                return 0, {}, False
            raise
        transforms = normalize_run.transforms if normalize_run is not None else ""
        source_encoding = normalize_run.encoding if normalize_run is not None else "utf-8"

        # Upstream: a short transcript is still mined (the chunker keeps text
        # below the min chunk size); only whitespace-only content is skipped.
        if not content or not content.strip():
            if receipt is not None:
                _complete_zero_output(
                    receipt,
                    collection,
                    source_file,
                    wing,
                    agent,
                    lock_held=True,
                    source_aliases=source_aliases,
                    extract_mode=extract_mode,
                    source_mtime=source_mtime,
                )
            return 0, {}, False

        if extract_mode == "general":
            from .general_extractor import extract_memories

            chunks = extract_memories(content, chunk_size=chunk_size)
        elif chunks is None:
            chunks = chunk_exchanges(content, chunk_size=chunk_size, min_chunk_size=min_chunk_size)

        if not chunks:
            if receipt is not None:
                _complete_zero_output(
                    receipt,
                    collection,
                    source_file,
                    wing,
                    agent,
                    lock_held=True,
                    source_aliases=source_aliases,
                    extract_mode=extract_mode,
                    source_mtime=source_mtime,
                )
            return 0, {}, False

        room = detect_convo_room(content) if extract_mode != "general" else None
        if dry_run:
            room_delta = _print_conversation_dry_run(filepath, chunks, room, extract_mode)
            return len(chunks), room_delta, False

        if receipt is not None:
            receipt.set_expected(drawers=len(chunks))
            receipt.running("writing-drawers")
        drawers_added, room_delta, skipped = _file_chunks_locked(
            collection,
            source_file,
            chunks,
            wing,
            room,
            agent,
            extract_mode,
            receipt,
            True,
            source_aliases,
            authored_at=authored_at,
            source_dir_ino=source_dir_ino,
            source_mtime=source_mtime,
            transforms=transforms,
            source_encoding=source_encoding,
            aaak_col=aaak_col,
            palace_path=palace_path,
        )
        if skipped:
            return 0, {}, True
        if extract_mode != "general":
            room_delta[room] += 1
        print(f"  + [{index:4}/{total_files}] {filepath.name[:50]:50} +{drawers_added}")
        return drawers_added, dict(room_delta), False
    except KeyboardInterrupt as exc:
        if receipt is not None and receipt.state not in {"COMPLETE", "ABORT", "FAIL"}:
            receipt.abort(exc, stage="conversation-interrupted")
        raise
    except Exception as exc:
        if receipt is not None and receipt.state not in {"COMPLETE", "ABORT", "FAIL"}:
            receipt.fail(exc, stage="conversation-write")
        raise


def _complete_zero_output(
    receipt,
    collection,
    source_file,
    wing,
    agent,
    lock_held: bool = False,
    source_aliases: tuple[str, ...] = (),
    extract_mode: str = "exchange",
    source_mtime: Optional[float] = None,
) -> None:
    receipt.set_expected(drawers=0, items=1)
    source_file = canonical_source_locator(source_file, local_path=True)
    lock_context = nullcontext() if lock_held else mine_lock(os.path.normcase(source_file))
    with lock_context:
        if _reuse_verified_receipt(
            receipt,
            collection,
            source_file=source_file,
            source_aliases=source_aliases,
        ):
            return

        prior = _current_prior_receipt(receipt)
        if prior is not None:
            _supersede_prior_receipt(receipt, prior)

        mutated = False
        incomplete_purge = False
        recovery_path = None
        stage = "snapshot-existing"
        try:
            receipt.running("snapshotting-existing")
            snapshot = snapshot_managed_source_rows(
                collection,
                source_file=source_file,
                source_identity=receipt.source["identity"],
                local_path=True,
                source_aliases=source_aliases,
            )
            recovery_path = receipt.store.prepare_rewrite_recovery(
                session=receipt,
                snapshots={"drawers": snapshot},
                source_file=source_file,
                local_path=True,
                source_aliases=source_aliases,
                previous_receipt=prior,
            )
            receipt.running("recovery-prepared")
            receipt.running("purging-existing")
            stage = "purge-existing-drawers"
            incomplete_purge = True
            purge_managed_source_snapshot(
                collection,
                snapshot,
                recovery_path=recovery_path,
                collection_name="drawers",
                source_file=source_file,
                source_identity=receipt.source["identity"],
                local_path=True,
                source_aliases=source_aliases,
            )
            incomplete_purge = False
            mutated = True
            receipt.running("zero-output-sentinel")
            stage = "zero-output-sentinel"
            _register_file(
                collection,
                source_file,
                wing,
                agent,
                extract_mode,
                source_mtime=source_mtime,
                receipt=receipt,
            )
            if prior is not None:
                receipt.record_invalidation(prior, reason="source-zero-output-purge")
            stage = "complete"
            receipt.complete(disposition="ZERO_OUTPUT")
            receipt.store.finalize_rewrite_recovery(
                receipt.source["identity"],
                receipt.receipt_id,
                collections={"drawers": collection},
            )
        except BaseException as exc:
            if receipt.state not in {"COMPLETE", "ABORT", "FAIL"}:
                if mutated or incomplete_purge:
                    try:
                        rollback_managed_source_rows(
                            collection,
                            snapshot,
                            recovery_path=recovery_path,
                            collection_name="drawers",
                            source_identity=receipt.source["identity"],
                            receipt_id=receipt.receipt_id,
                        )
                        receipt.discard_pending_invalidations()
                        receipt.store.discard_rewrite_recovery(
                            receipt.source["identity"],
                            receipt.receipt_id,
                            collections={"drawers": collection},
                        )
                    except Exception as rollback_exc:
                        error = ReceiptError("managed conversation rollback failed")
                        receipt.fail(error, stage="rollback-existing")
                        raise error from rollback_exc
                if isinstance(exc, Exception):
                    receipt.fail(exc, stage=stage)
            raise


def _current_prior_receipt(receipt: SourceWriteReceiptSession) -> Optional[dict]:
    """Resolve the latest predecessor after acquiring the per-source lock."""
    return receipt.store.find_current(receipt.source["identity"]) or receipt.previous_complete


def _supersede_prior_receipt(receipt: SourceWriteReceiptSession, prior: dict) -> None:
    reason = (
        "source-version-changed"
        if prior.get("source", {}).get("version_hash") != receipt.source["version_hash"]
        else "representation-or-config-changed"
    )
    receipt.supersede(prior, reason=reason)


def _print_conversation_dry_run(filepath, chunks, room, extract_mode) -> dict:
    room_delta = defaultdict(int)
    if extract_mode == "general":
        from collections import Counter

        type_counts = Counter(c.get("memory_type", "general") for c in chunks)
        types_str = ", ".join(f"{name}:{count}" for name, count in type_counts.most_common())
        print(f"    [DRY RUN] {filepath.name} → {len(chunks)} memories ({types_str})")
        for chunk in chunks:
            room_delta[chunk.get("memory_type", "general")] += 1
    else:
        print(f"    [DRY RUN] {filepath.name} → room:{room} ({len(chunks)} drawers)")
        room_delta[room] += 1
    return dict(room_delta)


def _is_ai_tool_path(path: Path) -> bool:
    """Return True when `path` lives inside a known AI-tool storage dir.

    Detected paths (exact-segment match — substrings like `.gemini-backup`
    or `.codex-archive` do NOT match):
      - any segment ``.codex`` (Codex CLI sessions / archives)
      - any segment ``.gemini`` (Gemini CLI sessions under ~/.gemini/tmp/...)
      - the consecutive segment pair ``.claude/projects`` (Claude Code).
        ``.claude`` alone is NOT matched — that is the settings/config dir,
        not a conversation source.

    Used by ``_resolve_wing`` to default the destination wing to
    ``wing_api`` when the user hasn't passed an explicit ``--wing``.
    """
    try:
        parts = path.resolve().parts
    except (OSError, RuntimeError):
        return False

    if ".codex" in parts:
        return True
    if ".gemini" in parts:
        return True
    for i in range(len(parts) - 1):
        if parts[i] == ".claude" and parts[i + 1] == "projects":
            return True
    return False


def _is_unchanged_since_last_mine(source_file: str, mined_mtimes: dict) -> bool:
    """True iff source_file was mined at the current schema AND its on-disk
    mtime still matches what was stored -- the mtime-aware replacement for
    "we've seen this source_file before" (transcripts are not immutable).

    False (re-mine) whenever the file isn't in mined_mtimes at all, its
    stored mtime is None (never recorded -- pre-mtime-tracking drawer, or
    getmtime failed when it was written), or getmtime fails right now
    (treat as changed rather than silently trusting stale data).
    """
    if source_file not in mined_mtimes:
        return False
    stored_mtime = mined_mtimes[source_file]
    if stored_mtime is None:
        return False
    try:
        current_mtime = os.path.getmtime(source_file)
    except OSError:
        return False
    return abs(stored_mtime - current_mtime) < 0.001


def _resolve_wing(convo_path: Path, wing: Optional[str]) -> str:
    """Determine the destination wing for ``mine_convos``.

    Precedence (first match wins):

      1. Explicit ``wing`` argument from the user — always wins, even on
         an AI-tool path. Empty string is treated as "no wing".
      2. AI-tool path detection — defaults to ``wing_api`` so Claude
         Code / Codex / Gemini conversations group under a single wing
         dedicated to API-sourced content.
      3. Basename fallback — sanitized via ``config.normalize_wing_name``
         (lowercase, spaces/hyphens collapsed to underscores). Shared
         single source of truth with ``cmd_init``,
         ``room_detector_local``, and ``miner.load_config`` so all
         wing-slug producers stay in sync.
    """
    from .config import normalize_wing_name

    if wing:
        return wing
    if _is_ai_tool_path(convo_path):
        return "wing_api"
    return normalize_wing_name(convo_path.name)


def _compute_hallways_for_wing_safe(wing, collection, drawers_filed, config=None):
    """Auto-populate the associative graph from the entities just mined.

    Best-effort: hallway computation must never fail an otherwise-good mine, and is
    skipped when nothing new was filed.
    """
    if drawers_filed <= 0:
        return
    try:
        from .hallways import compute_hallways_for_wing

        compute_hallways_for_wing(wing, col=collection, config=config)
    except Exception as exc:
        print(f"  (hallways skipped: {exc})")


def _normalize_convo_conversations(
    filepath: Path,
    source_file: str,
    collection,
    wing: str,
    agent: str,
    extract_mode: str,
    dry_run: bool,
) -> Optional[tuple[list, float]]:
    """Normalize a transcript file into its individual conversations.

    Upstream helper for unmanaged callers: registers the file as filed when
    there is nothing worth mining and returns None when the caller should
    skip it. An unparsed Codex rollout is never registered, so it stays
    eligible for retry. On success the second item is the mtime from the
    same ``fstat`` as the read.
    """
    try:
        conversations, source_mtime = normalize_conversations_with_mtime(str(filepath))
        conversations = [c for c in conversations if c]
    except UnparsedCodexTranscriptError as exc:
        logger.warning("Skipping %s: %s; source remains eligible for retry", filepath, exc)
        return None
    except (OSError, ValueError):
        if not dry_run:
            _register_file(collection, source_file, wing, agent, extract_mode)
        return None

    if not any(c.strip() for c in conversations):
        if not dry_run:
            _register_file(
                collection, source_file, wing, agent, extract_mode, source_mtime=source_mtime
            )
        return None

    return conversations, source_mtime


def _print_room_counts(room_counts) -> None:
    if room_counts:
        print("\n  By room:")
        for room, count in sorted(room_counts.items(), key=lambda x: x[1], reverse=True):
            print(f"    {room:20} {count} files")


def _yield_and_reopen(palace_path: str, collection, dry_run: bool):
    """Pass a file boundary, reopening the collection if requests ran in it.

    A request in the hub's handoff may close the backend under this handle (a
    search resets the Chroma caches after a transient index error). Reopening
    returns the cached collection when nothing closed it.
    """
    if not mine_yield_point() or dry_run:
        return collection
    return _open_convo_collection(palace_path, dry_run=False)


def _open_convo_collection(
    palace_path: str,
    *,
    dry_run: bool,
):
    """Open the conversation collection without creating it during dry-run."""
    if not dry_run:
        return get_collection(palace_path)

    try:
        return get_collection(
            palace_path,
            create=False,
            read_only=True,
        )
    except PalaceNotFoundError:
        # A missing palace or uninitialized collection represents empty
        # prior state to a dry-run. Do not create either one.
        return None


def mine_convos(
    convo_dir: str,
    palace_path: str,
    wing: str = None,
    agent: str = "mempalace",
    limit: int = 0,
    dry_run: bool = False,
    extract_mode: str = "exchange",
    raise_on_lock_conflict: bool = True,
    include_subagents: bool = False,
):
    """Serialize every mutating conversation run against one palace.

    extract_mode:
        "exchange" — default exchange-pair chunking (Q+A = one unit)
        "general"  — general extractor: decisions, preferences, milestones, problems, emotions
    include_subagents:
        False (default) — skip Claude Code ``subagents/`` directories
        True            — also mine subagent transcripts

    A live run holds the managed palace write scope (fork); dry-run skips it.
    ``MineAlreadyRunning`` propagates (upstream: the CLI and MCP callers
    render it); pass ``raise_on_lock_conflict=False`` for the fork's clean
    exit instead.
    The mine PID slot is cleaned up on every exit (upstream).
    """
    from .miner import _cleanup_mine_pid_file

    kwargs = {
        "convo_dir": convo_dir,
        "palace_path": palace_path,
        "wing": wing,
        "agent": agent,
        "limit": limit,
        "dry_run": dry_run,
        "extract_mode": extract_mode,
        "include_subagents": include_subagents,
    }
    try:
        if dry_run:
            return _mine_convos_impl(**kwargs)
        try:
            with managed_write_scope(palace_path, lock_factory=mine_palace_lock):
                return _mine_convos_impl(**kwargs)
        except MineAlreadyRunning:
            if raise_on_lock_conflict:
                raise
            print(
                f"mempalace: another mine is already running against {palace_path} - exiting cleanly.",
                file=sys.stderr,
            )
            return None
    finally:
        _cleanup_mine_pid_file()


def _mine_convos_impl(
    convo_dir: str,
    palace_path: str,
    wing: str = None,
    agent: str = "mempalace",
    limit: int = 0,
    dry_run: bool = False,
    extract_mode: str = "exchange",
    include_subagents: bool = False,
):
    """Mine a directory of conversation files into the palace.

    ``limit`` keeps the fork's meaning: the first N scanned sources, bound into
    the run's receipt config (upstream's "N new files" was not taken).
    """
    from .config import MempalaceConfig

    chatgpt_all_branches, chatgpt_include_thoughts = resolve_chatgpt_normalization_policy()

    writes_at_start = palace_write_serial()
    palace_config = MempalaceConfig(palace_path=palace_path)
    cfg_chunk_size = palace_config.chunk_size
    spellcheck = palace_config.convo_spellcheck
    # Only override MIN_CHUNK_SIZE when the user set min_chunk_size explicitly
    # (validated accessor; None keeps the convo 30-char floor).
    explicit_min = palace_config.min_chunk_size_explicit
    cfg_min_chunk_size = explicit_min if explicit_min is not None else MIN_CHUNK_SIZE

    convo_path = Path(convo_dir).expanduser().resolve()
    wing = _resolve_wing(convo_path, wing)

    files = scan_convos(convo_dir, include_subagents=include_subagents)
    if limit > 0:
        files = files[:limit]

    print(f"\n{'=' * 55}")
    print("  MemPalace Mine -- Conversations")
    print(f"{'=' * 55}")
    print(f"  Wing:    {wing}")
    print(f"  Source:  {convo_path}")
    print(f"  Files:   {len(files)}")
    print(f"  Palace:  {palace_path}")
    if dry_run:
        print("  DRY RUN -- nothing will be filed")
    print(f"{'-' * 55}\n")

    collection = _open_convo_collection(palace_path, dry_run=dry_run)
    aaak_col = None if dry_run else open_aaak_collection(palace_path)
    if not dry_run:
        # Recovery is palace-wide: a prior filesystem mine may have an
        # interrupted rewrite spanning both drawers and closets. Conversation
        # writes still emit drawers only, but recovery must see every managed
        # collection before it can safely reconcile that record.
        try:
            closets_collection = get_closets_collection(palace_path, create=False)
        except (_ChromaNotFoundError, PalaceNotFoundError):
            # Fresh conversation-only palaces do not have a closet index yet.
            # Omitting it preserves that lazy creation behavior; a pending
            # recovery that names closets still fails closed in the receipt
            # store rather than silently creating a new collection.
            closets_collection = None
        receipt_store = ReceiptStore(palace_path)
        recovery_collections = {"drawers": collection}
        if closets_collection is not None:
            recovery_collections["closets"] = closets_collection
        receipt_store.reconcile_pending_rewrites(recovery_collections)
        receipt_run = receipt_store.create_run(
            caller=agent,
            mode=f"conversations:{extract_mode}",
            config={
                "pipeline": "conversations",
                "wing": wing,
                "extract_mode": extract_mode,
                "normalize_version": NORMALIZE_VERSION,
                "chunk_size": cfg_chunk_size,
                "min_chunk_size": cfg_min_chunk_size,
                "conversation_chunk_schema_version": CONVERSATION_CHUNK_SCHEMA_VERSION,
                "conversation_chunk_budget_method": CONVERSATION_CHUNK_BUDGET_METHOD,
                "chatgpt_all_branches": chatgpt_all_branches,
                "chatgpt_include_thoughts": chatgpt_include_thoughts,
                "managed_output_collections": ["drawers"],
                "limit": limit,
                **({"spellcheck": True} if spellcheck else {}),
                **({"include_subagents": True} if include_subagents else {}),
            },
        )
    else:
        receipt_store = None
        receipt_run = None

    # Upstream's one-pass mined-set prefetch, scoped to this mine's candidate
    # files. Only the unmanaged (dry-run) path trusts it to skip a file: a
    # live run is managed, and its unchanged files are proven by verifying
    # their write receipt instead (same split as the project miner).
    mined_mtimes: dict = (
        prefetch_mined_set(
            collection, extract_mode=extract_mode, source_files=[str(f) for f in files]
        )
        if dry_run and collection is not None
        else {}
    )

    total_drawers = 0
    files_skipped = 0
    files_failed: list = []
    files_processed = 0
    room_counts = defaultdict(int)

    for i, filepath in enumerate(files, 1):
        collection = _yield_and_reopen(palace_path, collection, dry_run)
        files_processed = i
        source_file = str(filepath)
        try:
            if not _is_regular_source_file(filepath, convo_path):
                files_skipped += 1
                continue
            if dry_run and _is_unchanged_since_last_mine(source_file, mined_mtimes):
                files_skipped += 1
                continue
            drawers_added, room_delta, skipped = _process_conversation_file(
                filepath=filepath,
                collection=collection,
                wing=wing,
                agent=agent,
                extract_mode=extract_mode,
                dry_run=dry_run,
                index=i,
                total_files=len(files),
                receipt_store=receipt_store,
                receipt_run=receipt_run,
                chatgpt_all_branches=chatgpt_all_branches,
                chatgpt_include_thoughts=chatgpt_include_thoughts,
                chunk_size=cfg_chunk_size,
                min_chunk_size=cfg_min_chunk_size,
                spellcheck=spellcheck,
                aaak_col=aaak_col,
                palace_path=palace_path,
            )
        except MINE_ABORTS:
            raise
        except Exception as exc:
            files_failed.append(source_file)
            print(f"  ! [error] {filepath.name}: {type(exc).__name__}: {exc}", file=sys.stderr)
            continue
        if skipped:
            files_skipped += 1
        for r, n in room_delta.items():
            room_counts[r] += n
        total_drawers += drawers_added

    if not dry_run:
        # Hallways before the FTS5 validation: the latter opens a direct sqlite
        # connection to the Chroma DB, which can invalidate the live collection
        # handle on some Chroma builds and make the hallway fetch fail.
        _compute_hallways_for_wing_safe(wing, collection, total_drawers, config=palace_config)
        _validate_palace_fts5_after_mine(palace_path, writes_since=writes_at_start)

    print(f"\n{'=' * 55}")
    print("  Done.")
    print(f"  Files processed: {files_processed - files_skipped - len(files_failed)}")
    print_files_failed(files_failed)
    print(f"  Files skipped (already filed): {files_skipped}")
    print(f"  Drawers filed: {total_drawers}")
    _print_room_counts(room_counts)
    print('\n  Next: mempalace search "what you\'re looking for"')
    print(f"{'=' * 55}\n")
    # After the summary, so the operator still sees what was filed.
    raise_if_files_failed(files_failed, files_processed)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python convo_miner.py <convo_dir> [--palace PATH] [--limit N] [--dry-run]")
        sys.exit(1)
    from .config import MempalaceConfig

    mine_convos(sys.argv[1], palace_path=MempalaceConfig().palace_path)
