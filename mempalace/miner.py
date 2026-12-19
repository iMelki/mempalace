#!/usr/bin/env python3
"""
miner.py — Files everything into the palace.

Reads mempalace.yaml from the project directory to know the wing + rooms.
Routes each file to the right room based on content.
Stores verbatim chunks as drawers. No summaries. Ever.
"""

import fnmatch
import hashlib
import logging
import os
import re
import shlex
import stat
import sys
from collections import defaultdict
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Mapping, Optional

from . import paths
from ._env import env_str, parse_number
from .entity_detector import (
    _apply_known_systems_prepass,
    _entity_blocklist,
    _get_coca_filter,
    _use_english_filters,
)
from .fsio import atomic_write_json, decode_source, encoding_metadata, move_aside, read_source_text

# Module-level import so tests can patch it as
# ``mempalace.miner.compute_hallways_for_wing``. The integration call
# lives at the end of _mine_impl, alongside the existing
# ``_compute_topic_tunnels_for_wing`` post-mine block.
from .hallways import compute_hallways_for_wing
from .ids import ID_RECIPE, make_drawer_id_from_chunk
from .metadata_types import is_bookkeeping
from .mine_exclusions import (
    ExclusionPolicy,
    detect_variant_directories,
    format_variant_report,
    load_exclusion_policy,
    load_variant_settings,
    read_project_config,
)
from .mine_progress import (
    MineManifestDrift,
    MinePlanError,
    MinePlanJournal,
    MineProgressJournal,
    build_source_manifest,
    build_source_manifest_from_descriptors,
    load_source_manifest,
    miner_revision,
    publish_source_manifest,
    source_descriptor,
    source_path_for_item,
    validate_manifest_context,
    validate_source_bytes,
)
from .palace import (
    DRAWER_UPSERT_BATCH_SIZE,
    NORMALIZE_VERSION,
    MineAlreadyRunning,
    MineValidationError,
    StaleDrawerPurgeFailed,
    _candidate_entity_words,
    _open_collection_or_explain,
    _validate_palace_fts5_after_mine,
    build_closet_lines,
    drawers_removed,
    file_already_mined,
    get_closets_collection,
    get_collection,
    mine_lock,
    mine_palace_lock,
    mine_yield_point,
    open_aaak_collection,
    palace_write_serial,
    prefetch_complete_mtimes,
    print_files_failed,
    purge_file_closets,
    raise_if_files_failed,
    upsert_closet_lines,
)
from .palace_identity import PalaceIdentity, capture_palace_identity

# Re-exported: callers and tests import these from the miner.
from .project_config import (  # noqa: F401
    MEMPALACE_PROJECT_FILES,
    PROJECT_CONFIG_FILENAMES,
    find_project_config,
)
from .receipt_verifier import ReceiptVerificationError, verify_receipt
from .source_identity import source_directory_identity
from .timeutil import utc_now_iso
from .write_receipts import (
    LegacyReceiptUnreadableError,
    ManagedRunIdentity,
    ReceiptError,
    ReceiptIdentityError,
    ReceiptStore,
    SourceWriteReceiptSession,
    canonical_source_locator,
    complete_reused_receipt,
    config_hash,
    managed_write_scope,
    purge_managed_source_snapshot,
    require_managed_receipts,
    rollback_managed_source_rows,
    sha256_bytes,
    snapshot_managed_source_rows,
    write_receipted_collection_batch,
)

logger = logging.getLogger(__name__)


def _path_within_root(path: Path, root: Path) -> bool:
    try:
        path.expanduser().resolve().relative_to(root.expanduser().resolve())
        return True
    except (OSError, ValueError):
        return False


def _read_text_no_follow(filepath: Path, root: Path) -> Optional[tuple[str, float, str]]:
    """``(content, mtime, encoding)`` for a regular file under ``root``, else None.

    The mtime is from the same ``fstat`` that validated the file, so callers
    never need a later ``os.path.getmtime()`` that could observe an append
    (#22). See ``fsio.read_source_text`` for how the bytes are decoded.
    """
    if not _path_within_root(filepath, root):
        return None
    try:
        content, encoding, mtime = read_source_text(filepath, max_bytes=MAX_FILE_SIZE)
    except OSError:
        return None
    return content, mtime, encoding


PHP_EXTENSIONS = {
    # Compound Blade templates such as ``view.blade.php`` are covered by the
    # final ``.php`` suffix.
    ".php",
    ".php3",
    ".php4",
    ".php5",
    ".php7",
    ".php8",
    ".phtml",
    ".phps",
    ".phpt",
    ".inc",
    ".aw",
    ".fcgi",
    ".ctp",
    ".module",
    ".install",
    ".profile",
    ".theme",
    ".engine",
    ".twig",
    ".blade",
    ".tpl",
    ".latte",
    ".volt",
}

READABLE_EXTENSIONS = {
    ".txt",
    ".md",
    ".py",
    ".js",
    ".ts",
    ".jsx",
    ".tsx",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".html",
    ".css",
    ".java",
    ".go",
    ".rs",
    ".swift",
    ".kt",
    ".kts",
    ".rb",
    ".sh",
    ".csv",
    ".sql",
    ".toml",
    ".tex",
    ".bib",
    # C / C++
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".cc",
    ".cxx",
    ".inl",
    # C# / .NET
    ".cs",
    ".csproj",
    ".sln",
    ".razor",
    ".cshtml",
    # Dynamics 365 Business Central (AL language) source.
    ".al",
    # PowerShell scripts, the Windows counterpart of ``.sh`` above.
    ".ps1",
} | PHP_EXTENSIONS

SKIP_FILENAMES = {
    *MEMPALACE_PROJECT_FILES,
    ".gitignore",
    "package-lock.json",
}
# MemPalace's own per-project artifacts. Generated/vendored content is NOT
# listed here — that policy lives in `mempalace/mine_exclusions.py`, is
# configurable per project via the `exclude:` block of mempalace.yaml, and
# is seeded with this set so the miner keeps one decision point (#36).

# Re-export the shared defaults from ``config`` so legacy callers that
# import ``CHUNK_SIZE`` / ``CHUNK_OVERLAP`` / ``MIN_CHUNK_SIZE`` from
# ``mempalace.miner`` keep working unchanged. Single source of truth
# lives in ``config.DEFAULT_CHUNK_*``.
from .config import (  # noqa: E402  (kept here for the legacy alias)
    DEFAULT_CHUNK_OVERLAP as CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE as CHUNK_SIZE,
    DEFAULT_MIN_CHUNK_SIZE as MIN_CHUNK_SIZE,
)

MAX_FILE_SIZE = 500 * 1024 * 1024  # 500 MB — skip files larger than this.
MINE_LOCK_CONFLICT_EXIT_CODE = 75
# A safety rail against pathological generated artifacts (lockfiles not in
# SKIP_FILENAMES, vendored data dumps, etc.). Originally 500 to bound ONNX
# runtime `bad allocation` errors on Windows, but at CHUNK_SIZE=800
# that capped legitimate long-form content (full-text scholarly
# editions, novels) at ~400 KB. The new default leaves two orders of
# magnitude of safety margin against the original lockfile case
# (~1124 chunks for a large `pnpm-lock.yaml`) while not touching
# hand-written prose. Per-ONNX-call exposure is bounded by
# `DRAWER_UPSERT_BATCH_SIZE` (1000 chunks/batch) regardless of this cap,
# so the cap is a per-file admission rail, not a per-batch limit. Lower
# this via `MEMPALACE_MAX_CHUNKS_PER_FILE` or
# `mempalace mine --max-chunks-per-file N` if you hit ONNX bad_alloc on
# Windows; set to 0 to disable the cap entirely.
MAX_CHUNKS_PER_FILE = 50_000
# Long Claude Code sessions and large transcript exports routinely exceed
# 10 MB. The cap exists as a defensive rail against pathological binary
# files, not as a limit on legitimate text. Per-drawer size is bounded
# by CHUNK_SIZE, but larger sources still produce proportionally more
# drawers and therefore more storage, embedding, and processing work —
# and file reads are not streamed (the whole content is loaded into
# memory before chunking), so memory use scales with source size too.


def _resolve_max_chunks_per_file(override: Optional[int] = None) -> int:
    """Resolve the effective per-file chunk cap.

    Precedence: ``override`` (CLI flag) > ``MEMPALACE_MAX_CHUNKS_PER_FILE``
    env var > module-level ``MAX_CHUNKS_PER_FILE`` default. A sentinel
    value of ``0`` (from any source) disables the cap entirely. Negative
    values from either source emit a stderr warning and fall back to the
    module default so a misconfigured ``--max-chunks-per-file=-500`` typo
    (meaning "no, don't lower it that much") does not silently disable
    the cap and OOM on a generated artifact.
    """
    if override is not None:
        if override < 0:
            print(
                f"  ! WARNING: --max-chunks-per-file={override} is negative; "
                f"using default {MAX_CHUNKS_PER_FILE}",
                file=sys.stderr,
            )
            return MAX_CHUNKS_PER_FILE
        return int(override)
    raw = env_str("MEMPALACE_MAX_CHUNKS_PER_FILE")
    if raw is None:
        return MAX_CHUNKS_PER_FILE
    val = parse_number(raw, int)
    if val is None or val < 0:
        print(
            f"  ! WARNING: MEMPALACE_MAX_CHUNKS_PER_FILE={raw!r} is not a non-negative "
            f"integer; using default {MAX_CHUNKS_PER_FILE}",
            file=sys.stderr,
        )
        return MAX_CHUNKS_PER_FILE
    return val


# =============================================================================
# IGNORE MATCHING
# =============================================================================


class GitignoreMatcher:
    """Lightweight matcher for one directory's .gitignore patterns."""

    def __init__(self, base_dir: Path, rules: list):
        self.base_dir = base_dir
        self.rules = rules

    @staticmethod
    def _parse_rules(lines):
        """Parse an iterable of raw pattern strings into a list of rule dicts.

        Shared by :meth:`from_dir` and :meth:`from_patterns` so both paths
        stay in sync with the gitignore parsing semantics.
        """
        rules = []
        for raw_line in lines:
            line = str(raw_line).strip()
            if not line:
                continue

            if line.startswith("\\#") or line.startswith("\\!"):
                line = line[1:]
            elif line.startswith("#"):
                continue

            negated = line.startswith("!")
            if negated:
                line = line[1:]

            anchored = line.startswith("/")
            if anchored:
                line = line.lstrip("/")

            dir_only = line.endswith("/")
            if dir_only:
                line = line.rstrip("/")

            if not line:
                continue

            rules.append(
                {
                    "pattern": line,
                    "anchored": anchored,
                    "dir_only": dir_only,
                    "negated": negated,
                }
            )
        return rules

    @classmethod
    def from_dir(cls, dir_path: Path):
        gitignore_path = dir_path / ".gitignore"
        if not gitignore_path.is_file():
            return None

        try:
            lines = gitignore_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            return None

        rules = cls._parse_rules(lines)
        if not rules:
            return None
        return cls(dir_path, rules)

    @classmethod
    def from_patterns(cls, base_dir: Path, patterns):
        """Create a matcher from an explicit list of gitignore-inspired pattern strings.

        Supports a gitignore-inspired subset of pattern syntax for
        ``exclude_patterns`` in ``mempalace.yaml``.  Patterns are parsed by
        the same rule parser used for ``.gitignore`` files, so familiar
        constructs (trailing ``/`` for dir-only, leading ``/`` for anchoring,
        ``!`` negation, ``**`` globs) work as expected.  Full gitignore
        semantics are not guaranteed for every edge case.

        ``patterns`` must be a list of strings.  A single string is coerced
        to a one-element list for convenience.  Non-string entries are
        converted via ``str()``.
        """
        if isinstance(patterns, str):
            patterns = [patterns]
        rules = cls._parse_rules(patterns)
        if not rules:
            return None
        return cls(base_dir, rules)

    def matches(self, path: Path, is_dir: bool = None):
        try:
            relative = path.relative_to(self.base_dir).as_posix().strip("/")
        except ValueError:
            return None

        if not relative:
            return None

        if is_dir is None:
            is_dir = path.is_dir()

        ignored = None
        for rule in self.rules:
            if self._rule_matches(rule, relative, is_dir):
                ignored = not rule["negated"]
        return ignored

    def _rule_matches(self, rule: dict, relative: str, is_dir: bool) -> bool:
        pattern = rule["pattern"]
        parts = relative.split("/")
        pattern_parts = pattern.split("/")

        if rule["dir_only"]:
            target_parts = parts if is_dir else parts[:-1]
            if not target_parts:
                return False
            if rule["anchored"] or len(pattern_parts) > 1:
                return self._match_from_root(target_parts, pattern_parts)
            return any(fnmatch.fnmatch(part, pattern) for part in target_parts)

        if rule["anchored"] or len(pattern_parts) > 1:
            return self._match_from_root(parts, pattern_parts)

        return any(fnmatch.fnmatch(part, pattern) for part in parts)

    def _match_from_root(self, target_parts: list, pattern_parts: list) -> bool:
        """Whether ``pattern_parts`` matches a prefix of ``target_parts``.

        ``**`` spans zero or more path segments. A pattern that is consumed
        before the path is matches (an ignored directory covers everything
        under it); a path that is consumed first matches only if what is
        left of the pattern is all ``**``.

        Solved as a table over (path index, pattern index), so the cost is
        the product of the two lengths. The obvious recursion branches on
        every ``**`` and is exponential in the number of ``**`` segments: a
        ``.gitignore`` line of a dozen of them, in a repository the user
        only cloned, kept ``mempalace mine`` busy for minutes.
        """
        # Adjacent ``**`` segments mean the same as one.
        pattern = [
            part
            for index, part in enumerate(pattern_parts)
            if not (part == "**" and index and pattern_parts[index - 1] == "**")
        ]
        n, m = len(target_parts), len(pattern)
        # match[i][j]: target_parts[i:] is matched by pattern[j:].
        match = [[False] * (m + 1) for _ in range(n + 1)]
        for i in range(n + 1):
            match[i][m] = True
        for j in range(m - 1, -1, -1):
            match[n][j] = pattern[j] == "**" and match[n][j + 1]
        for i in range(n - 1, -1, -1):
            segment = target_parts[i]
            for j in range(m - 1, -1, -1):
                part = pattern[j]
                if part == "**":
                    match[i][j] = match[i][j + 1] or match[i + 1][j]
                else:
                    match[i][j] = fnmatch.fnmatch(segment, part) and match[i + 1][j + 1]
        return match[0][0]


def load_gitignore_matcher(dir_path: Path, cache: dict):
    """Load and cache one directory's .gitignore matcher."""
    if dir_path not in cache:
        cache[dir_path] = GitignoreMatcher.from_dir(dir_path)
    return cache[dir_path]


def _repo_common_dir(project_path: Path) -> Optional[Path]:
    """Resolve the Git directory holding a checkout's shared exclude file."""
    git_dir = project_path / ".git"
    if git_dir.is_file():
        marker = git_dir.read_text(encoding="utf-8", errors="surrogateescape").strip()
        if not marker.startswith("gitdir:") or not marker[7:].strip():
            return None
        git_dir = project_path / marker[7:].strip()
    elif not git_dir.is_dir():
        return None
    try:
        common = (
            (git_dir / "commondir").read_text(encoding="utf-8", errors="surrogateescape").strip()
        )
    except FileNotFoundError:
        return git_dir
    return git_dir / common if common else None


def load_repo_exclude_matcher(project_path: Path, cache: dict):
    """Cache common Git excludes, anchored at the checkout's project root.

    Linked worktrees point to their administration directory through a
    ``.git`` file, then to the shared Git directory through ``commondir``.
    Its exclude patterns have lower precedence than per-directory gitignores.
    The tuple cache key keeps these rules separate from directory matchers.
    """
    cache_key = (project_path, "git_info_exclude")
    if cache_key not in cache:
        try:
            common = _repo_common_dir(project_path)
            lines = (
                (common / "info" / "exclude").read_text(encoding="utf-8", errors="surrogateescape")
                if common is not None
                else ""
            )
        except OSError:
            cache[cache_key] = None
        else:
            cache[cache_key] = GitignoreMatcher.from_patterns(project_path, lines.splitlines())
    return cache[cache_key]


def is_gitignored(path: Path, matchers: list, is_dir: bool = False) -> bool:
    """Apply active .gitignore matchers in ancestor order; last match wins."""
    ignored = False
    for matcher in matchers:
        decision = matcher.matches(path, is_dir=is_dir)
        if decision is not None:
            ignored = decision
    return ignored


_DEFAULT_POLICY_CACHE: Optional[ExclusionPolicy] = None


def default_exclusion_policy() -> ExclusionPolicy:
    """The built-in policy, seeded with MemPalace's own project artifacts.

    Cached: the walk consults it once per directory entry, and the pattern
    split is pure work over constant data.
    """
    global _DEFAULT_POLICY_CACHE
    if _DEFAULT_POLICY_CACHE is None:
        _DEFAULT_POLICY_CACHE = load_exclusion_policy(None, artifact_files=SKIP_FILENAMES)
    return _DEFAULT_POLICY_CACHE


def resolve_mine_exclusion_policy(
    project_dir: str,
    config: Optional[Mapping] = None,
) -> ExclusionPolicy:
    """Resolve the effective exclusion policy for one project directory.

    ``config`` may be an already-parsed ``mempalace.yaml`` mapping (the mine
    path has one in hand); otherwise the file is re-read quietly.
    """
    parsed = config if isinstance(config, Mapping) else read_project_config(project_dir)
    return load_exclusion_policy(parsed, artifact_files=SKIP_FILENAMES)


def should_skip_dir(dir_path, policy: Optional[ExclusionPolicy] = None) -> bool:
    """Skip known generated/cache directories before gitignore matching.

    ``dir_path`` is a directory name or its full ``Path``. The membership test
    lives in the configurable exclusion policy (``mempalace/mine_exclusions.py``);
    ``SKIP_DIRS`` seeds its default set, so behaviour with no project config is
    a strict superset of the previous hardcoded check.

    With a full path, layout-dependent cases are also detected (upstream): a
    ``worktrees`` directory is skipped ONLY when it sits directly under a
    ``.claude`` directory (``<project>/.claude/worktrees/``), the Claude Code
    worktree layout containing duplicate checkouts. A genuine
    ``src/worktrees`` package still mines.
    """
    active = policy if policy is not None else default_exclusion_policy()
    if isinstance(dir_path, Path):
        dirname = dir_path.name
        if dirname == "worktrees" and dir_path.parent.name == ".claude":
            return True
    else:
        dirname = str(dir_path)
    return active.excludes_dir(dirname)


def should_skip_file(filename: str, policy: Optional[ExclusionPolicy] = None) -> bool:
    """Return True when a filename must not be ingested."""
    active = policy if policy is not None else default_exclusion_policy()
    return active.excludes_file(filename)


def normalize_include_paths(include_ignored: list) -> set:
    """Normalize comma-parsed include paths into project-relative POSIX strings."""
    normalized = set()
    for raw_path in include_ignored or []:
        candidate = str(raw_path).strip().strip("/")
        if candidate:
            normalized.add(Path(candidate).as_posix())
    return normalized


def is_exact_force_include(path: Path, project_path: Path, include_paths: set) -> bool:
    """Return True when a path exactly matches an explicit include override."""
    if not include_paths:
        return False

    try:
        relative = path.relative_to(project_path).as_posix().strip("/")
    except ValueError:
        return False

    return relative in include_paths


def is_force_included(path: Path, project_path: Path, include_paths: set) -> bool:
    """Return True when a path or one of its ancestors/descendants was explicitly included."""
    if not include_paths:
        return False

    try:
        relative = path.relative_to(project_path).as_posix().strip("/")
    except ValueError:
        return False

    if not relative:
        return False

    for include_path in include_paths:
        if relative == include_path:
            return True
        if relative.startswith(f"{include_path}/"):
            return True
        if include_path.startswith(f"{relative}/"):
            return True

    return False


def _apply_exclude_patterns_to_prescanned_files(
    files: list, project_path: Path, exclude_patterns: list, include_ignored: list
) -> list:
    """Filter a caller-provided (already-scanned) file list by exclude_patterns.

    scan_project() applies exclude_patterns itself, but a caller that passes
    its own pre-scanned ``files`` list bypasses that -- so callers reusing a
    scan (e.g. the init double-scan) still need per-project exclusions
    applied here. force_include paths are preserved, matching scan_project's
    own precedence.
    """
    include_paths = normalize_include_paths(include_ignored)
    exclude_matcher = GitignoreMatcher.from_patterns(project_path, exclude_patterns)
    if exclude_matcher is None:
        return files
    return [
        file_path
        for file_path in files
        if is_force_included(file_path, project_path, include_paths)
        or exclude_matcher.matches(file_path, is_dir=False) is not True
    ]


# =============================================================================
# CONFIG
# =============================================================================


def _valid_room_name(value) -> str | None:
    """``value`` as ``sanitize_name`` returns it, or None when it is rejected."""
    from .config import sanitize_name

    try:
        return sanitize_name(value, "room")
    except ValueError:
        return None


def _clean_room_names(rooms: list, source: str) -> list:
    """``rooms`` with names that are safe to store on drawers and print.

    A project config can arrive with a cloned repository, and room names reach
    wake-up text. A rejected name becomes its slug, as ``rooms.py`` does for
    proposed names, and keeps its config spelling as ``match_name``, so files
    route exactly as before and only the stored name changes. With no usable slug
    the room is dropped and its files fall through to the other rooms or
    ``general``. Either way the file is still mined. Only scalars are turned into
    text, because yaml aliases can build a small value whose text form is
    exponentially large.
    """
    clean = []
    for room in rooms:
        raw = room.get("name") if isinstance(room, dict) else None
        name = _valid_room_name(raw)
        if name is None:
            from .rooms import slugify_room

            text = str(raw) if isinstance(raw, (str, int, float)) else ""
            name = _valid_room_name(slugify_room(text)) if text else None
            outcome = f"using '{name}'" if name else "skipping that room"
            shown = ascii(text[:80]) if text else f"of type {type(raw).__name__}"
            print(f"  Invalid room name {shown} in {source}: {outcome}.", file=sys.stderr)
            if name:
                clean.append({**room, "name": name, "match_name": text})
        else:
            clean.append({**room, "name": name})
    return clean


def load_config(project_dir: str) -> dict:
    """Load the project config from ``project_dir``.

    Resolution order is :data:`PROJECT_CONFIG_FILENAMES`: ``mempalace.yaml``,
    ``mempalace.yml``, then the legacy ``mempal.yaml`` and ``mempal.yml``.
    Without any of them the auto-detected defaults are returned.
    """
    import yaml

    resolved_project_dir = Path(project_dir).expanduser().resolve()
    config_path = find_project_config(resolved_project_dir)
    if config_path is None:
        from .config import normalize_wing_name

        # Normalize the dirname-derived fallback wing the same way
        # ``cmd_init`` and ``room_detector_local`` do — otherwise a
        # hyphenated project mined without a yaml file lands under a
        # raw-name wing while ``topics_by_wing`` was keyed under the
        # normalized slug, silently dropping every topic tunnel.
        wing_name = normalize_wing_name(resolved_project_dir.name)
        print(
            f"  No mempalace.yaml found in {resolved_project_dir} "
            f"— using auto-detected defaults (wing='{wing_name}'). "
            "Directories with the same basename will share a wing; "
            "add mempalace.yaml to disambiguate.",
            file=sys.stderr,
        )
        return {
            "wing": wing_name,
            "rooms": [
                {
                    "name": "general",
                    "description": "All project files",
                    "keywords": ["general"],
                }
            ],
        }
    with open(config_path, encoding="utf-8") as f:
        config = yaml.safe_load(f)
    if isinstance(config, dict) and isinstance(config.get("rooms"), list):
        config["rooms"] = _clean_room_names(config["rooms"], config_path.name)
    return config


# =============================================================================
# FILE ROUTING — which room does this file belong to?
# =============================================================================

_TOKEN_SPLIT = re.compile(r"[-_./]+")


def _tokens(value: str) -> set:
    """Split ``value`` into lowercased tokens bounded by ``-``, ``_``, ``.`` or ``/``."""
    return {t for t in _TOKEN_SPLIT.split(value.lower()) if t}


def _name_matches(a: str, b: str) -> bool:
    """Return True when ``a`` and ``b`` match as equal strings or as
    separator-bounded tokens of each other.

    Prevents incidental substring collisions (e.g., ``"views" in "interviews"``)
    that a raw ``in`` check would produce, while preserving the intended
    match for real tokens (e.g., ``"frontend"`` in ``"frontend-app"``).
    """
    a = a.lower()
    b = b.lower()
    if a == b:
        return True
    return b in _tokens(a) or a in _tokens(b)


def _match_name(room: dict) -> str:
    """The spelling ``room`` routes by, which is never a slug made from it.

    A slug can be as short as ``c``, and content scoring would count that letter.
    """
    return room.get("match_name", room["name"])


def detect_room(filepath: Path, content: str, rooms: list, project_path: Path) -> str:
    """
    Route a file to the right room.
    Priority:
    1. Folder path matches a room name
    2. Filename matches a room name or keyword
    3. Content keyword scoring
    4. Fallback: "general"
    """
    relative = str(filepath.relative_to(project_path)).lower()
    filename = filepath.stem.lower()
    content_lower = content[:2000].lower()

    # Priority 1: folder path matches room name or keywords
    # str() coercion: YAML parses bare numeric keywords (e.g. 2024) as ints.
    path_parts = relative.replace("\\", "/").split("/")
    for part in path_parts[:-1]:  # skip filename itself
        for room in rooms:
            candidates = [str(_match_name(room)).lower()] + [
                str(k).lower() for k in room.get("keywords", [])
            ]
            if any(_name_matches(part, c) for c in candidates):
                return room["name"]

    # Priority 2: filename matches room name
    for room in rooms:
        if _name_matches(filename, _match_name(room)):
            return room["name"]

    # Priority 3: keyword scoring from room keywords + name
    scores = defaultdict(int)
    for room in rooms:
        keywords = room.get("keywords", []) + [_match_name(room)]
        for kw in keywords:
            count = content_lower.count(str(kw).lower())
            scores[room["name"]] += count

    if scores:
        best = max(scores, key=scores.get)
        if scores[best] > 0:
            return best

    return "general"


# =============================================================================
# CHUNKING
# =============================================================================


def chunk_text(
    content: str,
    source_file: str,
    chunk_size: int = None,
    chunk_overlap: int = None,
    min_chunk_size: int = None,
) -> list:
    """
    Split content into drawer-sized chunks.
    Tries to split on paragraph/line boundaries.
    Returns list of {"content": str, "chunk_index": int, "line_start": int, "line_end": int}

    ``line_start`` / ``line_end`` are 1-indexed line numbers in the stripped
    source, giving an approximate locator for where the chunk came from.
    Closet pointers use this to emit ``YYYY-MM-DD:L42-L78`` segments
    so retrieval can jump straight to the right span without opening the
    whole drawer.

    Optional params override module-level defaults when provided.
    """
    if chunk_size is None:
        chunk_size = CHUNK_SIZE
    if chunk_overlap is None:
        chunk_overlap = CHUNK_OVERLAP
    if min_chunk_size is None:
        min_chunk_size = MIN_CHUNK_SIZE

    # Defensive invariant guard. ``MempalaceConfig.chunk_*`` already
    # enforces these and falls back to defaults on bad config.json
    # values, but ``chunk_text`` is a public function — direct callers
    # (tests, library users, future caller paths) might still pass
    # values that would loop forever. Fail fast and loud rather than
    # hang.
    if not isinstance(chunk_size, int) or chunk_size <= 0:
        raise ValueError(f"chunk_size must be a positive int, got {chunk_size!r}")
    if not isinstance(chunk_overlap, int) or chunk_overlap < 0:
        raise ValueError(f"chunk_overlap must be a non-negative int, got {chunk_overlap!r}")
    if chunk_overlap > chunk_size // 2:
        # The windowing loop pulls ``end`` back to a boundary only when that
        # boundary is past ``start + chunk_size // 2`` (the rfind guards below),
        # so a pulled chunk always spans more than ``chunk_size // 2`` chars.
        # ``start = end - chunk_overlap`` therefore advances only while
        # ``chunk_overlap <= chunk_size // 2``; a larger overlap makes ``start``
        # stall or move backward and the loop spins forever on short-line
        # content. The largest safe value is ``chunk_size // 2`` (half,
        # rounded down for odd sizes), which still advances and stays allowed.
        raise ValueError(
            f"chunk_overlap ({chunk_overlap}) must be at most chunk_size // 2 "
            f"({chunk_size // 2}); a larger overlap can loop forever on "
            f"short-line content"
        )
    if not isinstance(min_chunk_size, int) or min_chunk_size < 0:
        raise ValueError(f"min_chunk_size must be a non-negative int, got {min_chunk_size!r}")

    # Clean up
    content = content.strip()
    if not content:
        return []

    chunks = []
    start = 0
    chunk_index = 0

    # Running newline tallies for the 1-indexed (line_start, line_end)
    # locators emitted below. These replace the previous per-chunk
    # ``content.count("\n", 0, pos)`` full-prefix rescans, which were O(pos)
    # each and O(N*K) over K chunks: a 287 MB / ~433k-chunk file scanned
    # ~1.2e14 bytes and ran for days, indistinguishable from a hang.
    # ``start`` and ``end`` each advance monotonically for any
    # ``chunk_overlap < chunk_size // 2`` (the default 800/100 config and
    # every sane override), so counting only the newly-scanned span is O(N)
    # total. Each position sequence keeps its own anchor; a backward step
    # (a paragraph-boundary pull under a pathological near-``chunk_size``
    # overlap, or a negative index) falls back to the exact full-prefix
    # count. That fallback is defensive and does not fire on a terminating
    # mine: the current windowing cannot send a filed chunk's ``start``
    # backward without also entering a pre-existing infinite loop (overlap
    # >= chunk_size // 2), so the else-branches read as uncovered. They keep
    # every value byte-identical to the old form if the windowing ever gains
    # a loop guard that admits backward steps.
    _nl_before_start = 0
    _start_anchor = 0
    _nl_before_end = 0
    _end_anchor = 0

    while start < len(content):
        end = min(start + chunk_size, len(content))

        # Try to break at paragraph boundary
        if end < len(content):
            newline_pos = content.rfind("\n\n", start, end)
            if newline_pos > start + chunk_size // 2:
                end = newline_pos
            else:
                newline_pos = content.rfind("\n", start, end)
                if newline_pos > start + chunk_size // 2:
                    end = newline_pos

        chunk = content[start:end].strip()
        if len(chunk) >= min_chunk_size:
            # 1-indexed line range in the stripped source.
            # Approximate locator (±1 at boundaries is fine for "jump to
            # roughly here"); exact-quote positioning is a future tier.
            # ``str.count`` with bounds (not slicing) still avoids allocating
            # a substring per chunk. The incremental anchors
            # additionally avoid rescanning the whole prefix each time, the
            # actual O(N*K) cost. Two anchors because ``start`` and
            # ``end`` are distinct monotonic sequences; a backward step
            # re-derives the value exactly from position 0.
            if start >= _start_anchor:
                _nl_before_start += content.count("\n", _start_anchor, start)
                _start_anchor = start
                line_start = _nl_before_start + 1
            else:
                line_start = content.count("\n", 0, start) + 1
            if end >= _end_anchor:
                _nl_before_end += content.count("\n", _end_anchor, end)
                _end_anchor = end
                line_end = _nl_before_end + 1
            else:
                line_end = content.count("\n", 0, end) + 1
            chunks.append(
                {
                    "content": chunk,
                    "chunk_index": chunk_index,
                    "line_start": line_start,
                    "line_end": line_end,
                }
            )
            chunk_index += 1

        start = end - chunk_overlap if end < len(content) else end

    return chunks


# =============================================================================
# PALACE — ChromaDB operations
# =============================================================================


_ENTITY_REGISTRY_PATH = str(paths.state_path("known_entities.json"))
_ENTITY_REGISTRY_CACHE: dict = {"mtime": None, "names": frozenset(), "raw": {}}
_ENTITY_EXTRACT_WINDOW = 5000  # chars of content scanned for capitalized words
_ENTITY_METADATA_LIMIT = 25  # max entities packed into the metadata field


def reset_entity_registry_cache() -> None:
    """Clear the in-process known-entities cache.

    ``_ENTITY_REGISTRY_PATH`` is resolved once at import time against
    whatever ``HOME`` was at that moment, and ``_ENTITY_REGISTRY_CACHE`` is a
    module-level dict gated only by that path's mtime — nothing ever resets
    it between units of work in a long-lived process. mempalace#41: in the
    test suite this let a predecessor test's `known_entities.json` write
    change a later, unrelated test's closet documents and receipt config,
    since all tests in a session share one temp ``HOME``. Mirrors the
    inline invalidation `add_to_known_entities` already does on write; call
    this directly when a caller (notably the test suite's autouse fixture)
    needs the cache empty regardless of whether a write happened.
    """
    _ENTITY_REGISTRY_CACHE["mtime"] = None
    _ENTITY_REGISTRY_CACHE["names"] = frozenset()
    _ENTITY_REGISTRY_CACHE["raw"] = {}


def _refresh_known_entities_cache() -> None:
    """Reload ``~/.mempalace/known_entities.json`` into the module cache if
    its mtime changed since the last read. Shared by ``_load_known_entities``
    (flat set) and ``_load_known_entities_raw`` (category dict), so callers
    can pick whichever shape they need without duplicating the mtime-gated
    disk read.
    """
    try:
        mtime = os.path.getmtime(_ENTITY_REGISTRY_PATH)
    except OSError:
        if _ENTITY_REGISTRY_CACHE["mtime"] is not None:
            _ENTITY_REGISTRY_CACHE["mtime"] = None
            _ENTITY_REGISTRY_CACHE["names"] = frozenset()
            _ENTITY_REGISTRY_CACHE["raw"] = {}
        return

    if _ENTITY_REGISTRY_CACHE["mtime"] == mtime:
        return

    names: set = set()
    raw: dict = {}
    try:
        import json

        with open(_ENTITY_REGISTRY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            raw = data
            for cat_key, cat in data.items():
                # Special wing-keyed map — its inner values are topic
                # names but its outer keys are wings, which must NOT be
                # surfaced as known entities. Pull the topic names out
                # explicitly instead of treating it as a generic category.
                if cat_key == "topics_by_wing" and isinstance(cat, dict):
                    for topic_list in cat.values():
                        if isinstance(topic_list, list):
                            names.update(str(n) for n in topic_list if n)
                    continue
                if isinstance(cat, list):
                    names.update(str(n) for n in cat if n)
                elif isinstance(cat, dict):
                    names.update(str(k) for k in cat.keys() if k)
    except Exception:
        names = set()
        raw = {}

    _ENTITY_REGISTRY_CACHE["mtime"] = mtime
    _ENTITY_REGISTRY_CACHE["names"] = frozenset(names)
    _ENTITY_REGISTRY_CACHE["raw"] = raw


def _load_known_entities() -> frozenset:
    """Flat set of every known entity name (across all categories).

    Cached by mtime; invalidated when the registry file changes.
    """
    _refresh_known_entities_cache()
    return _ENTITY_REGISTRY_CACHE["names"]


def _load_known_entities_raw() -> dict:
    """Full category-dict view of the registry, shape
    ``{"category": ["Name1", ...], ...}``. Cached by mtime.

    Consumed by modules (e.g., fact_checker) that need to reason about
    categories rather than a flat name set. Never returns a mutable
    reference to the cache — callers get a shallow copy.
    """
    _refresh_known_entities_cache()
    return dict(_ENTITY_REGISTRY_CACHE["raw"])


def _set_wing_topics(existing: dict, wing_key: str, topics_for_wing: list, coerce) -> None:
    """Update ``existing['topics_by_wing'][wing_key]`` to the deduped list.

    Replaces (does not union) the wing's topic list — re-running ``init``
    should reflect the user's latest confirmation rather than accumulate
    stale labels. Empty input drops the wing entry; an empty map drops
    the ``topics_by_wing`` key entirely.
    """
    topics_map = existing.get("topics_by_wing")
    if not isinstance(topics_map, dict):
        topics_map = {}
    seen_lower: set = set()
    ordered: list = []
    for n in topics_for_wing:
        name = coerce(n)
        if not name:
            continue
        key = name.lower()
        if key in seen_lower:
            continue
        seen_lower.add(key)
        ordered.append(name)
    if ordered:
        topics_map[wing_key] = ordered
    else:
        topics_map.pop(wing_key, None)
    if topics_map:
        existing["topics_by_wing"] = topics_map
    else:
        existing.pop("topics_by_wing", None)


def _registry_to_merge_into(registry_path) -> Optional[dict]:
    """The registry to merge into, or ``None`` when nothing may be written.

    The merge rewrites the file whole, so folding a read that did not conclude
    into an empty dict is what erased every category the registry held. Only
    ``FileNotFoundError`` establishes that there is no registry here. A
    truncated write, a byte that is not UTF-8, a hand-edit that lost a brace
    and a file this process may not read are four different answers, and none
    of them says the registry was empty.

    A registry that reads but is not a JSON object is renamed aside first, and
    the empty dict returned then starts a fresh one beside its bytes. A
    registry that could not be read at all, or could not be moved aside,
    answers ``None``: what is in memory at that point is one call's entities,
    and writing those over a registry nobody read is how a permission bit
    turns into a lost registry.

    Printed rather than logged: the one caller is ``mempalace init``, which
    configures no logging handler.
    """
    import json as _json

    try:
        raw = registry_path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        print(
            f"  ! Not writing {registry_path}: it exists and could not be read "
            f"({exc}), so it is not overwritten",
            file=sys.stderr,
        )
        return None
    try:
        # ``utf-8-sig`` rather than ``utf-8``: a BOM is what a Windows editor
        # leaves on an otherwise valid registry, and ``json.loads`` on bytes
        # accepts one, so decoding by hand has to accept it too.
        loaded = _json.loads(raw.decode("utf-8-sig"))
    except ValueError:
        # Both failures this catches are ValueErrors: JSONDecodeError for
        # text that is not JSON, UnicodeDecodeError for bytes that are not
        # UTF-8. Catching only the first is what let the second out of this
        # call and into ``mempalace init`` as a traceback.
        loaded = None
    if isinstance(loaded, dict):
        return loaded
    try:
        kept_at = move_aside(registry_path, label="unreadable")
    except OSError as exc:
        print(
            f"  ! Not writing {registry_path}: it does not parse and could not be "
            f"moved aside ({exc}), so it is not overwritten",
            file=sys.stderr,
        )
        return None
    if kept_at is not None:
        print(
            f"  ! Registry at {registry_path} does not parse; "
            f"kept it as {kept_at} and started a new one",
            file=sys.stderr,
        )
    return {}


def add_to_known_entities(entities_by_category: dict, wing: str = None) -> Optional[str]:
    """Union ``entities_by_category`` into ``~/.mempalace/known_entities.json``.

    Accepts ``{category: [names]}`` shape as produced by ``mempalace init``
    and merges into the registry the miner reads at mine time. Existing
    categories are preserved untouched unless also present in the input;
    for categories present in both, entries are unioned case-insensitively
    without changing the on-disk ordering of pre-existing names.

    If a category is stored on-disk as ``{name: code}`` (the alternate
    miner-supported shape, used by dialect-style configs), new names are
    added as keys with ``None`` values so existing code mappings aren't
    overwritten. A later compress pass can assign codes.

    When ``wing`` is provided AND ``entities_by_category`` contains a
    ``topics`` list, those topics are also recorded under
    ``topics_by_wing[wing]`` (case-insensitive dedup, preserving the
    casing of the first observed name). This is the signal source for
    ``palace_graph.compute_topic_tunnels`` at mine time. Topics for a
    wing are *replaced*, not unioned, so a re-run of ``init`` reflects
    the user's latest confirmation rather than accumulating stale labels
    indefinitely.

    The in-process cache is invalidated on write so same-process callers
    (notably ``cmd_init`` → ``cmd_mine`` in sequence) see the update
    immediately instead of waiting for a mtime re-check.

    Returns the registry path as a string for logging, or ``None`` when the
    registry was left alone and nothing was written, so a caller does not
    report an update that did not happen.
    """
    from pathlib import Path as _Path

    registry_path = _Path(_ENTITY_REGISTRY_PATH)
    registry_path.parent.mkdir(parents=True, exist_ok=True)

    # A registry this call cannot merge into is kept rather than written over,
    # and ``None`` here means nothing was written at all.
    existing = _registry_to_merge_into(registry_path)
    if existing is None:
        return None

    def _coerce_name(value):
        if not value:
            return None
        name = str(value)
        return name if name else None

    # Separate the topics_by_wing key from regular categories so we don't
    # treat it as a flat name-list elsewhere in this function.
    topics_for_wing = None
    if wing and isinstance(wing, str) and wing.strip():
        topics_for_wing = entities_by_category.get("topics") or []

    for category, names in entities_by_category.items():
        if category == "topics_by_wing":
            # Reserved key — managed separately below.
            continue
        if not isinstance(names, list) or not names:
            continue
        current = existing.get(category)
        if isinstance(current, list):
            seen_lower = {str(n).lower() for n in current}
            for n in names:
                name = _coerce_name(n)
                if not name:
                    continue
                if name.lower() not in seen_lower:
                    current.append(name)
                    seen_lower.add(name.lower())
        elif isinstance(current, dict):
            seen_lower = {str(name).lower() for name in current}
            for n in names:
                name = _coerce_name(n)
                if not name or name.lower() in seen_lower:
                    continue
                current[name] = None
                seen_lower.add(name.lower())
        else:
            # Missing or unrecognized shape — seed as a fresh list, deduped
            seen: set = set()
            ordered: list = []
            for n in names:
                name = _coerce_name(n)
                if not name:
                    continue
                key = name.lower()
                if key in seen:
                    continue
                seen.add(key)
                ordered.append(name)
            existing[category] = ordered

    if topics_for_wing is not None:
        _set_wing_topics(existing, wing.strip(), topics_for_wing, _coerce_name)

    atomic_write_json(registry_path, existing)

    # Invalidate in-process cache so later calls in the same run see the write.
    reset_entity_registry_cache()

    return str(registry_path)


def get_topics_by_wing() -> dict:
    """Return ``topics_by_wing`` from the global registry as a dict.

    Returns ``{}`` if the registry is missing, malformed, or has no
    ``topics_by_wing`` key. Casing is preserved from disk; callers that
    need case-insensitive comparison should normalize themselves.
    """
    raw = _load_known_entities_raw()
    topics_map = raw.get("topics_by_wing")
    if not isinstance(topics_map, dict):
        return {}
    out: dict = {}
    for wing, topics in topics_map.items():
        if not isinstance(wing, str) or not wing.strip():
            continue
        if isinstance(topics, list):
            cleaned = [str(t) for t in topics if isinstance(t, str) and t.strip()]
            if cleaned:
                out[wing.strip()] = cleaned
    return out


_HALL_KEYWORDS_CACHE = None


def detect_hall(content: str) -> str:
    """Route content to a hall based on keyword scoring.

    Halls connect rooms within a wing — they categorize the TYPE of content
    (emotional, technical, family, etc.) while rooms categorize the TOPIC.
    """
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

    if scores:
        return max(scores, key=scores.get)
    return "general"


def _is_cjk_entity_char(char: str) -> bool:
    # Unicode 17 blocks keep newer Han characters recognized on older Python runtimes.
    codepoint = ord(char)
    return char in "々〆〇〻" or any(
        start <= codepoint <= end
        for start, end in (
            (0x1100, 0x11FF),
            (0x2E80, 0x2EFF),
            (0x302E, 0x302F),
            (0x3040, 0x30FF),
            (0x3130, 0x318F),
            (0x31C0, 0x31FF),
            (0x3400, 0x4DBF),
            (0x4E00, 0x9FFF),
            (0xA960, 0xA97F),
            (0xAC00, 0xD7FF),
            (0xF900, 0xFAFF),
            (0xFF65, 0xFF9F),
            (0xFFA0, 0xFFDC),
            (0x1AFF0, 0x1AFFF),
            (0x1B000, 0x1B16F),
            (0x20000, 0x2A6DF),
            (0x2A700, 0x2EE5F),
            (0x2F800, 0x2FA1F),
            (0x30000, 0x3347F),
        )
    )


def _is_variation_selector(char: str) -> bool:
    return 0xFE00 <= ord(char) <= 0xFE0F or 0xE0100 <= ord(char) <= 0xE01EF


def _extract_entities_for_metadata(
    content: str,
    *,
    known_entities=None,
    entity_languages=None,
) -> str:
    """Extract entity names from content for metadata tagging.

    Combines the user's known-entity registry (cached across calls) with
    capitalized words appearing ≥2 times in the first ``_ENTITY_EXTRACT_WINDOW``
    chars. Filters out the closet stoplist (``When``, ``After``, ``The``, …)
    so sentence-starters don't masquerade as proper nouns.

    Returns semicolon-separated string suitable for ChromaDB metadata
    filtering. The list is truncated to ``_ENTITY_METADATA_LIMIT`` entries
    *before* joining so a name is never cut in half.
    """
    import re

    from .palace import _ENTITY_STOPLIST

    matched: set = set()

    known = _load_known_entities() if known_entities is None else frozenset(known_entities)
    for name in known:
        # Case-insensitive match — mirrors entity_detector.py's init-time
        # behavior so a known entity like "Aya" tags drawers that mention
        # "aya" / "AYA" / "Aya". Without re.IGNORECASE, lowercase mentions
        # in chat transcripts and voice-typed content get silently untagged.
        # CJK text can join names directly to adjacent words or particles.
        # Keep the guard on each non-CJK edge of a mixed-script name.
        left = "" if _is_cjk_entity_char(name[0]) else r"(?<!\w)"
        end = len(name) - 1
        while end > 0 and _is_variation_selector(name[end]):
            end -= 1
        right = "" if _is_cjk_entity_char(name[end]) else r"(?!\w)"
        if re.search(left + re.escape(name) + right, content, re.IGNORECASE):
            matched.add(name)

    from .config import MempalaceConfig

    entity_langs = MempalaceConfig().entity_languages
    entity_stoplist = {w.lower() for w in _ENTITY_STOPLIST} | _entity_blocklist(entity_langs)
    coca_filter = _get_coca_filter() if _use_english_filters(entity_langs) else frozenset()
    window = content[:_ENTITY_EXTRACT_WINDOW]
    # Known-systems compound pre-pass. Detects
    # multi-word product names atomically and masks them from the window so
    # the single-word extraction below doesn't decompose them into their
    # constituent tokens (which would then either get COCA-filtered or
    # appear as wrongly-attributed standalone entities).
    working_window, compound_counts = _apply_known_systems_prepass(window)
    words = _candidate_entity_words(working_window, entity_languages=entity_languages)
    freq: dict = dict(compound_counts)
    for w in words:
        if w.lower() in entity_stoplist:
            continue
        # Drop common English content words
        # ("Code", "Line", "Note", "Phase", …) from per-drawer entity
        # metadata so they don't poison hallways/tunnels/search.
        if w.lower() in coca_filter:
            continue
        freq[w] = freq.get(w, 0) + 1
    for w, c in freq.items():
        if c >= 2 and len(w) > 2:
            matched.add(w)

    if not matched:
        return ""
    # Truncate the *list*, not the joined string — never split a name.
    capped = sorted(matched)[:_ENTITY_METADATA_LIMIT]
    return ";".join(capped)


# ─────────────────────────────────────────────────────────────────────────────
# Content-date extraction
#
# Hierarchy (first match wins):
#   1. Filename — ISO regex on stem, then dateutil fuzzy parse for natural-
#      language formats (handles "April-6th-2011-notes", "Nov-8-2024", etc.)
#   2. YAML frontmatter — date / created / published field
#   3. Content body, first ~10 lines:
#        a. ISO regex (YYYY-MM-DD / YYYY/MM/DD / YYYY.MM.DD)
#        b. Slash dates with locale auto-disambiguation
#           (if any day > 12 appears in the file, lock locale to DD/MM)
#        c. dateutil fuzzy parse for natural-language ("November 8, 2024",
#           "April 6th 2011", "8 Nov 2024", etc.)
#   4. Filesystem mtime (os.path.getmtime)
#   5. None — caller falls back to filed_at
#
# The "approximate locator" philosophy applies: this is a metadata enrichment
# that makes closet pointers honest for content with embedded dates, NOT a
# bulletproof timeline-reconstruction tool. Files with no date markers
# anywhere and no filesystem mtime return None (caller uses filed_at).
# ─────────────────────────────────────────────────────────────────────────────


_ORDINAL_SUFFIX_RE = re.compile(r"\b(\d+)(st|nd|rd|th)\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b")
_SLASH_DATE_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b")

# Gate for dateutil fallback. A candidate string must match ONE of these
# patterns to be considered a real date — otherwise dateutil's fuzzy mode
# would hallucinate dates from any digit-bearing text (for example
# "tmp_random_file_5" → 2026-05-05, "Version 3.3.6" → 2006-03-03,
# "Tested with 1000 drawers" → 1000-05-22, etc.). The fuzzy=True flag is
# never set — dateutil only runs in strict mode on a substring we've
# already validated.
#
# Three accepted shapes (all require a 4-digit year explicitly):
#   1. Numeric: 4-digit year + separator + 1-2 digit month + separator + 1-2 digit day,
#      for example 2024-11-08, 2024 11 08, 2024/06/15 or 2024.11.08
#   2. Month-name + day + year: "November 8 2024", "Nov 8 2024", "Apr 6 2011"
#   3. Day + month-name + year: "8 November 2024", "8 Nov 2024", "6 April 2011"
#
# Partial dates ("2024-06", "notes.2024", "Nov 8", "April 6") are
# DELIBERATELY rejected — without all three components we'd fall back to
# padding from today's date, which is hallucination, not extraction.
_MONTH_NAME = (
    r"(?:january|february|march|april|may|june|july|august|"
    r"september|october|november|december|"
    r"jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)"
)
_VALID_DATE_RE = re.compile(
    r"(?:"
    # Shape 1: YYYY sep MM sep DD (sep = - / . or whitespace)
    r"\b\d{4}[-/.\s]+\d{1,2}[-/.\s]+\d{1,2}\b"
    r"|"
    # Shape 2: month-name + day + year
    r"\b" + _MONTH_NAME + r"\.?[-\s]+\d{1,2}(?:st|nd|rd|th)?[,\s-]+\d{4}\b"
    r"|"
    # Shape 3: day + month-name + year
    r"\b\d{1,2}(?:st|nd|rd|th)?[-\s]+" + _MONTH_NAME + r"\.?[,\s-]+\d{4}\b"
    r")",
    re.IGNORECASE,
)


def _try_iso_match(text: str) -> Optional[str]:
    """Try to extract YYYY-MM-DD from text via the ISO regex. Returns ISO string or None."""
    m = _ISO_DATE_RE.search(text)
    if not m:
        return None
    try:
        from datetime import date

        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except (ValueError, TypeError):
        return None


def _try_filename_date(source_file: str) -> Optional[str]:
    """Extract date from filename stem.

    ISO regex first (catches the canonical ``2024-11-08*`` diary pattern).
    Then a strict regex gate (``_VALID_DATE_RE``) screens for complete
    natural-language dates before invoking dateutil. ``fuzzy=True`` is
    NOT used — it hallucinates dates on any digit-bearing input. Junk
    filenames like ``tmp_random_file_5`` or ``notes.2024`` return None
    so the caller falls through to frontmatter / content / mtime.
    """
    try:
        stem = Path(source_file).stem
    except (TypeError, ValueError):
        return None
    if not stem:
        return None

    # ISO direct: "2024-11-08", "2024-11-08-notes", etc.
    iso = _try_iso_match(stem)
    if iso:
        return iso

    # Natural language: "April-6th-2011-notes", "Nov-8-2024", etc.
    # Preprocess: strip ordinals, dashes/underscores → spaces.
    normalized = _ORDINAL_SUFFIX_RE.sub(r"\1", stem).replace("-", " ").replace("_", " ")

    # Gate: require a complete date pattern. Without this, dateutil would
    # accept any digit-bearing junk and fabricate a date.
    m = _VALID_DATE_RE.search(normalized)
    if not m:
        return None

    try:
        from dateutil import parser as dateutil_parser

        # Parse the matched substring only, no fuzzy mode.
        dt = dateutil_parser.parse(m.group(0))
        return dt.strftime("%Y-%m-%d")
    except (ValueError, OverflowError, ImportError):
        return None
    except Exception:
        # dateutil can raise unexpected exceptions on weird input; treat as no match.
        return None


def _try_frontmatter_date(content: str) -> Optional[str]:
    """Extract date from YAML frontmatter date / created / published field.

    Uses ``str.find`` to locate the closing ``\\n---`` delimiter and slices
    the frontmatter directly. The earlier implementation split the entire
    file into lines just to scan the first handful — wasteful on large
    files.
    """
    if not content:
        return None
    stripped = content.lstrip()
    if not stripped.startswith("---"):
        return None

    # Locate the closing "\n---" without materializing a line-list.
    end_pos = stripped.find("\n---", 3)
    if end_pos == -1:
        return None

    frontmatter_text = stripped[3:end_pos].strip()
    if not frontmatter_text:
        return None

    try:
        import yaml

        data = yaml.safe_load(frontmatter_text)
    except Exception:
        return None

    if not isinstance(data, dict):
        return None

    for field in ("date", "created", "published"):
        value = data.get(field)
        if value is None:
            continue
        # yaml.safe_load may parse ISO dates as datetime.date/datetime objects directly.
        if hasattr(value, "strftime"):
            return value.strftime("%Y-%m-%d")
        # Otherwise parse via dateutil.
        try:
            from dateutil import parser as dateutil_parser

            dt = dateutil_parser.parse(str(value))
            return dt.strftime("%Y-%m-%d")
        except (ValueError, OverflowError, ImportError):
            continue
        except Exception:
            continue
    return None


def _try_content_body_date(content: str) -> Optional[str]:
    """Scan first ~10 lines of content body for a date.

    Order within the scan:
      1. ISO regex (highest signal)
      2. Slash dates with locale auto-disambiguation (DD/MM vs MM/DD)
      3. dateutil fuzzy for natural-language ("November 8, 2024" etc.)

    Uses ``str.find`` to skip frontmatter and bounded ``str.split(..., 10)``
    to bound the head extraction — never materializes a full line-list on a
    large file.
    """
    if not content:
        return None

    stripped = content.lstrip()

    # Skip frontmatter if present, using ``find`` instead of full split.
    if stripped.startswith("---"):
        end_fm = stripped.find("\n---", 3)
        if end_fm != -1:
            eol = stripped.find("\n", end_fm + 1)
            if eol != -1:
                stripped = stripped[eol + 1 :]

    # Bounded split — maxsplit=10 caps the work to 10 newline scans rather
    # than splitting the entire file just to look at the first 10 lines.
    head = "\n".join(stripped.split("\n", 10)[:10])
    if not head:
        return None

    # 1. ISO regex — explicit, highest confidence.
    iso = _try_iso_match(head)
    if iso:
        return iso

    # 2. Slash dates with locale auto-disambiguation.
    slash_matches = _SLASH_DATE_RE.findall(head)
    if slash_matches:
        # If any first-number > 12, the locale MUST be DD/MM (otherwise that
        # number couldn't be a month). Lock it for ALL dates in this file.
        is_dd_mm = any(int(m[0]) > 12 for m in slash_matches)
        first = slash_matches[0]
        a, b, y = int(first[0]), int(first[1]), int(first[2])
        if y < 100:
            # Two-digit year — stdlib convention: 70-99 → 19xx, 00-69 → 20xx.
            y = 1900 + y if y >= 70 else 2000 + y
        try:
            from datetime import date

            if is_dd_mm:
                return date(y, b, a).isoformat()
            return date(y, a, b).isoformat()
        except (ValueError, TypeError):
            pass  # Fall through to dateutil fuzzy.

    # 3. dateutil natural-language fallback. Strict regex gate first
    # (no fuzzy=True) — without it, dateutil hallucinates dates from any
    # digit-bearing text. The gate requires a complete year+month+day
    # pattern OR a month-name + day + year combination.
    m = _VALID_DATE_RE.search(head)
    if not m:
        return None
    try:
        from dateutil import parser as dateutil_parser

        dt = dateutil_parser.parse(m.group(0))
        return dt.strftime("%Y-%m-%d")
    except (ValueError, OverflowError, ImportError):
        return None
    except Exception:
        return None


def _try_mtime_date(source_file: str) -> Optional[str]:
    """Filesystem mtime → ISO date."""
    try:
        mtime = os.path.getmtime(source_file)
    except (OSError, TypeError):
        return None
    try:
        return datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
    except (OSError, ValueError, OverflowError):
        return None


def _extract_content_date(source_file: str, content: str) -> Optional[str]:
    """Extract a content date from source_file or content.

    Returns ISO 'YYYY-MM-DD' string, or None if no date can be determined.
    See module-level comment block for the full hierarchy + design rationale.
    """
    return _extract_content_date_with_source(source_file, content)[0]


def _extract_content_date_with_source(source_file: str, content: str) -> tuple[Optional[str], str]:
    """Return the inferred date and its evidence source, not verified authorship.

    Preserve the existing extraction precedence. ``unknown`` means no date
    was found; callers must not treat filing time as an extracted date.
    """
    # 1. Filename
    result = _try_filename_date(source_file)
    if result:
        return result, "filename"

    # 2. YAML frontmatter
    result = _try_frontmatter_date(content)
    if result:
        return result, "frontmatter"

    # 3. Content body
    result = _try_content_body_date(content)
    if result:
        return result, "body"

    # 4. Filesystem mtime
    result = _try_mtime_date(source_file)
    if result:
        return result, "mtime"

    # 5. Nothing found — caller falls back to filed_at.
    return None, "unknown"


def _build_drawer_metadata(
    wing: str,
    room: str,
    source_file: str,
    chunk_index: int,
    agent: str,
    content: str,
    source_mtime: Optional[float],
    line_start: Optional[int] = None,
    line_end: Optional[int] = None,
    content_date: Optional[str] = None,
    content_date_source: Optional[str] = None,
    source_dir_ino: Optional[str] = None,
    source_encoding: str = "utf-8",
) -> dict:
    """Build the metadata dict for one drawer without upserting.

    Split out from ``add_drawer`` so ``process_file`` can batch all chunks
    of a file into a single ``collection.upsert`` — one embedding forward
    pass per batch instead of per chunk.

    ``line_start`` / ``line_end`` are optional 1-indexed line
    numbers in the source file. ``content_date`` is the optional ISO date
    extracted from filename / frontmatter / content body / mtime. When
    passed, they're stored in metadata so closet pointers can carry
    "where in the source" + "when the content is from" info. When omitted
    (legacy callers, pre-Tier-6a drawers), the keys are absent from the
    returned dict and downstream code falls back to ``filed_at`` for the
    date and the 3-segment closet pointer format.

    ``content_date_source`` records which extraction tier supplied the
    date: filename, frontmatter, body, or mtime. A supplied date with no
    recorded source is marked ``unknown``, never inferred retroactively.

    ``source_dir_ino`` — the inode of the directory this file was read
    from, as ``source_identity`` takes it. ``sync`` compares it against the
    inode answering at the moment the verdict is formed, so a volume that is
    away, a volume mounted in its place, and a bind mount over it all fail to
    corroborate a removal. ``None`` when the directory could not be stat'ed,
    and the key is then absent, which leaves that drawer exactly where it
    was.

    ``source_encoding`` is the codec the file decoded with; it is stamped
    only when it is not UTF-8.

    ``chunk_total`` (see #21) is stamped by the drawer writers, not here.
    """
    metadata = {
        "wing": wing,
        "room": room,
        "source_file": source_file,
        "chunk_index": chunk_index,
        "added_by": agent,
        "filed_at": utc_now_iso(),
        "normalize_version": NORMALIZE_VERSION,
        "id_recipe": ID_RECIPE,
    }
    if source_mtime is not None:
        # Chroma persists numeric metadata at six fractional digits. Normalize
        # before write so exact receipt readback compares the stored value.
        metadata["source_mtime"] = round(float(source_mtime), 6)
    if line_start is not None:
        metadata["line_start"] = line_start
    if line_end is not None:
        metadata["line_end"] = line_end
    if content_date:
        metadata["content_date"] = content_date
        metadata["content_date_source"] = content_date_source or "unknown"
    if source_dir_ino:
        metadata["source_dir_ino"] = source_dir_ino
    metadata.update(encoding_metadata(source_encoding))
    metadata["hall"] = detect_hall(content)
    entities = _extract_entities_for_metadata(content)
    if entities:
        metadata["entities"] = entities
    return metadata


def _names_the_palace(palace_path, identity: PalaceIdentity) -> bool:
    """True when ``palace_path`` is a spelling of the directory ``identity`` was captured on."""
    try:
        return capture_palace_identity(palace_path).key == identity.key
    except OSError:
        return False


def add_drawer(
    collection,
    wing: str,
    room: str,
    content: str,
    source_file: str,
    chunk_index: int,
    agent: str,
    palace_path: Optional[str] = None,
):
    """Add one drawer to the palace.

    Kept for backward compatibility with external callers. In-tree the
    miner uses ``_build_drawer_metadata`` + a batched ``collection.upsert``
    to amortize the embedding model's forward-pass cost across chunks.

    The write holds the exclusive palace write lock of the palace the collection came
    from: a collection returned by ``get_collection`` carries the palace identity captured
    when it was opened (its origin). The lock is bound to that identity, which is verified
    and never resolved again. ``palace_path`` is optional and only a cross-check: when
    given it must name the same directory (same file identity), or the call is refused
    with ``ValueError``.
    A collection whose origin cannot be verified (a bare ``chromadb`` collection, or a
    directory that is no longer the one the collection was opened on) is refused too
    (``PalaceIdentityError``), never written unlocked.
    Raises ``PalaceWriteLocked`` when another writer holds the lock.
    """
    identity = getattr(getattr(collection, "_origin", None), "identity", None)
    if not isinstance(identity, PalaceIdentity):
        raise ValueError(
            "add_drawer refused: the collection has no verifiable palace origin. Pass a "
            "collection returned by get_collection()."
        )
    # Refuse before reading or embedding anything for a moved palace, and on a filesystem
    # with no inode, where a writer cannot prove it keeps the directory it opened.
    identity.verify(for_write=True)
    if palace_path is not None and not _names_the_palace(palace_path, identity):
        raise ValueError(
            "add_drawer refused: palace_path does not match the palace the collection "
            "belongs to, so the lock would not cover the write."
        )
    drawer_id = make_drawer_id_from_chunk(wing, room, source_file, chunk_index)
    try:
        source_mtime = os.path.getmtime(source_file)
    except OSError:
        source_mtime = None
    # An external caller's drawer names a source file the same way a mined one
    # does, and ``sync`` decides both by the same rule.
    source_dir_ino = source_directory_identity(source_file)
    metadata = _build_drawer_metadata(
        wing,
        room,
        source_file,
        chunk_index,
        agent,
        content,
        source_mtime,
        source_dir_ino=source_dir_ino,
    )
    from .palace import exclusive_palace_writer

    with exclusive_palace_writer(identity, operation="add_drawer"):
        collection.upsert(documents=[content], ids=[drawer_id], metadatas=[metadata])
    return True


# =============================================================================
# PROCESS ONE FILE
# =============================================================================


def _prefetched_as_mined(source_file: str, mined_mtimes: Optional[dict]) -> bool:
    """True when the prefetched groups prove ``file_already_mined()`` would
    return True: a complete group's stored mtime matches the file's on-disk
    mtime within the same 1 ms tolerance. False means "ask the palace", never
    "not mined".
    """
    if not mined_mtimes:
        return False
    stored = mined_mtimes.get(source_file)
    if not stored:
        return False
    try:
        current_mtime = os.path.getmtime(source_file)
    except OSError:
        return False
    return any(abs(mtime - current_mtime) < 0.001 for mtime in stored)


def process_file(
    filepath: Path,
    project_path: Path,
    collection,
    wing: str,
    rooms: list,
    agent: str,
    dry_run: bool,
    closets_col=None,
    receipt_store: Optional[ReceiptStore] = None,
    receipt_run: Optional[ManagedRunIdentity] = None,
    expected_source: Optional[Mapping] = None,
    chunk_size: int = None,
    chunk_overlap: int = None,
    min_chunk_size: int = None,
    max_chunks_per_file: Optional[int] = None,
    mined_mtimes: Optional[dict] = None,
    aaak_col=None,
) -> tuple:
    """Read, chunk, route, and file one file under its locks.

    Locks before reading so a waiting invocation cannot retain stale bytes.
    Returns ``(drawer_count, room_name, skip_reason)``. ``skip_reason`` is
    ``None`` on success and on every ordinary skip path, ``"chunk_cap"`` when
    the per-file chunk cap refused the file (nothing written, no receipt
    started), and ``"purge_failed"`` when an unmanaged stale-drawer purge raised.

    ``mined_mtimes`` is :func:`prefetch_complete_mtimes`'s map for this mine;
    an unmanaged file it proves already filed is skipped without a query.
    """
    require_managed_receipts(
        dry_run=dry_run,
        receipt_store=receipt_store,
        receipt_run=receipt_run,
        operation="project process_file",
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
            return _process_file_locked(
                filepath=Path(source_file),
                project_path=Path(canonical_source_locator(project_path, local_path=True)),
                collection=collection,
                wing=wing,
                rooms=rooms,
                agent=agent,
                dry_run=dry_run,
                closets_col=closets_col,
                receipt_store=receipt_store,
                receipt_run=receipt_run,
                source_aliases=(raw_source_alias,),
                expected_source=expected_source,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                min_chunk_size=min_chunk_size,
                max_chunks_per_file=max_chunks_per_file,
                mined_mtimes=mined_mtimes,
                aaak_col=aaak_col,
            )


def _process_file_locked(
    filepath: Path,
    project_path: Path,
    collection,
    wing: str,
    rooms: list,
    agent: str,
    dry_run: bool,
    closets_col=None,
    receipt_store: Optional[ReceiptStore] = None,
    receipt_run: Optional[ManagedRunIdentity] = None,
    source_aliases: tuple[str, ...] = (),
    expected_source: Optional[Mapping] = None,
    chunk_size: int = None,
    chunk_overlap: int = None,
    min_chunk_size: int = None,
    max_chunks_per_file: Optional[int] = None,
    mined_mtimes: Optional[dict] = None,
    aaak_col=None,
) -> tuple:
    """Read, chunk, route, and file one file. See :func:`process_file` for the result."""

    require_managed_receipts(
        dry_run=dry_run,
        receipt_store=receipt_store,
        receipt_run=receipt_run,
        operation="project _process_file_locked",
    )

    source_file = str(filepath)
    managed = not dry_run and receipt_store is not None and receipt_run is not None
    effective_min = min_chunk_size if min_chunk_size is not None else MIN_CHUNK_SIZE
    if (
        not managed
        and not dry_run
        and (
            _prefetched_as_mined(source_file, mined_mtimes)
            or file_already_mined(collection, source_file, check_mtime=True)
        )
    ):
        return 0, "general", None

    try:
        # Upstream: a file outside the project root (a symlink escape) or one
        # over MAX_FILE_SIZE is not read at all.
        if not _path_within_root(filepath, project_path) or filepath.is_symlink():
            raise OSError(f"not a regular file under the project root: {filepath}")
        stat_before = filepath.stat()
        if stat_before.st_size > MAX_FILE_SIZE:
            raise OSError(f"file too large ({stat_before.st_size // (1024 * 1024)} MB)")
        raw_content = filepath.read_bytes()
        stat_after = filepath.stat()
    except OSError as exc:
        if expected_source is not None:
            raise MineManifestDrift(
                f"source index {expected_source.get('index')} is no longer readable"
            ) from exc
        return 0, "general", None
    if expected_source is not None:
        validate_source_bytes(
            path=filepath,
            project_path=project_path,
            item=expected_source,
            content=raw_content,
            stat_before=stat_before,
            stat_after=stat_after,
        )

    # Bind the receipt to the exact retained source bytes, before any
    # transformation; decode as upstream's RFC 002 reader does (universal
    # newlines, a recorded encoding for non-UTF-8 sources).
    content, source_encoding = decode_source(raw_content, universal_newlines=True)
    content = content.strip()
    # The mtime paired with the bytes actually read (upstream #22): never a later re-stat.
    source_mtime = stat_before.st_mtime

    room = "general"
    chunks: list = []
    if len(content) >= effective_min:
        room = detect_room(filepath, content, rooms, project_path)
        chunks = chunk_text(
            content,
            source_file,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            min_chunk_size=min_chunk_size,
        )
        effective_cap = _resolve_max_chunks_per_file(max_chunks_per_file)
        if effective_cap > 0 and len(chunks) > effective_cap:
            # Refused before any receipt starts: the palace keeps what it had.
            print(
                f"  ! [skip] {filepath.name[:50]:50} produced {len(chunks)} chunks "
                f"(> {effective_cap}); raise via --max-chunks-per-file or "
                f"MEMPALACE_MAX_CHUNKS_PER_FILE (set 0 to disable), or add to "
                f"SKIP_FILENAMES if this is a generated artifact",
                file=sys.stderr,
            )
            return 0, room, "chunk_cap"
    receipt: Optional[SourceWriteReceiptSession] = None
    if managed:
        source_digest = sha256_bytes(raw_content)
        recovery_collections = {"drawers": collection}
        if closets_col is not None:
            recovery_collections["closets"] = closets_col
        receipt_store.reconcile_pending_rewrites(
            recovery_collections,
            source_identity=receipt_store.source_identity(source_file, local_path=True),
        )
        receipt = receipt_store.begin_source(
            run=receipt_run,
            source_locator=source_file,
            source_content_hash=source_digest,
            source_version_hash=source_digest,
            source_size_bytes=len(raw_content),
            adapter_name="filesystem",
            adapter_version=str(NORMALIZE_VERSION),
            local_path=True,
        )
        if _reuse_verified_receipt(
            receipt,
            collection,
            closets_col,
            source_file=source_file,
            source_aliases=source_aliases,
        ):
            return 0, "general", None

    try:
        if len(content) < effective_min:
            if receipt is not None:
                _complete_zero_output(
                    receipt=receipt,
                    collection=collection,
                    closets_col=closets_col,
                    source_file=source_file,
                    lock_held=True,
                    source_aliases=source_aliases,
                )
            return 0, "general", None

        if dry_run:
            print(f"    [DRY RUN] {filepath.name} -> room:{room} ({len(chunks)} drawers)")
            return len(chunks), room, None

        if receipt is not None:
            receipt.set_expected(drawers=len(chunks))

        drawers_added, skipped = _persist_file_chunks(
            collection=collection,
            closets_col=closets_col,
            source_file=source_file,
            content=content,
            chunks=chunks,
            wing=wing,
            room=room,
            agent=agent,
            receipt=receipt,
            lock_held=True,
            source_aliases=source_aliases,
            source_mtime=source_mtime,
            source_encoding=source_encoding,
            source_dir_ino=source_directory_identity(filepath),
            aaak_col=aaak_col,
        )
        if skipped:
            return 0, room, None
        return drawers_added, room, None
    except KeyboardInterrupt as exc:
        if receipt is not None and receipt.state not in {"COMPLETE", "ABORT", "FAIL"}:
            receipt.abort(exc, stage="filesystem-interrupted")
        raise
    except Exception as exc:
        if receipt is not None and receipt.state not in {"COMPLETE", "ABORT", "FAIL"}:
            receipt.fail(exc, stage="filesystem-write")
        raise


def legacy_unreadable_report_lines(receipt_store: Optional[ReceiptStore]) -> list[str]:
    """Run-report lines for sources whose legacy receipt scan was incomplete."""
    flagged = receipt_store.legacy_unreadable_sources if receipt_store is not None else {}
    if not flagged:
        return []
    return [
        f"  Legacy receipts: legacy-receipt-unreadable for {len(flagged)} source(s).",
        "    A legacy receipt event blocked on read; those sources were treated as not "
        "complete (re-mined, fail closed per source).",
    ]


def _report_if_legacy_unreadable(
    receipt_store: Optional[ReceiptStore],
    filepath: Path,
    display_index: int,
    total: int,
    source_index: int,
) -> None:
    """Print a progress line when this source was flagged legacy-receipt-unreadable."""
    if receipt_store is None:
        return
    identity = receipt_store.source_identity(str(filepath), local_path=True)
    if identity in receipt_store.legacy_unreadable_sources:
        print(
            f"  ! [{display_index:4}/{total}] source-index:{source_index} "
            "legacy-receipt-unreadable (treated as not complete)"
        )


class _ReceiptedCollectionWriter:
    """Narrow adapter for helpers that only need collection.upsert()."""

    def __init__(
        self,
        collection,
        receipt: SourceWriteReceiptSession,
        source_file: str,
        *,
        collection_name: str,
        kind: str,
    ):
        self._collection = collection
        self._receipt = receipt
        self._source_file = source_file
        self._collection_name = collection_name
        self._kind = kind

    def upsert(self, **kwargs):
        return write_receipted_collection_batch(
            self._collection,
            "upsert",
            kwargs,
            session=self._receipt,
            source_file=self._source_file,
            collection_name=self._collection_name,
            kind=self._kind,
            local_path=True,
        )


#: Fixed label recorded in place of the rollback wrapper's message in the FAIL receipt.
ROLLBACK_FAILED_DIAGNOSTIC_ID = "managed-source-rollback-failed"


def _exception_label(exc: BaseException, limit: int = 500) -> str:
    """One line naming an exception's type and message, bounded for logs and stderr."""
    text = " ".join(str(exc).split())
    if len(text) > limit:
        text = text[:limit] + "..."
    return f"{type(exc).__module__}.{type(exc).__qualname__}: {text}"


def _exception_type_name(exc: BaseException) -> str:
    return f"{type(exc).__module__}.{type(exc).__qualname__}"


def _rollback_file_mutations(
    receipt: SourceWriteReceiptSession,
    mutated: list[tuple[str, object, object]],
    *,
    recovery_path: Path,
    collections: dict[str, object],
    incomplete_purge: Optional[tuple[str, object, object]] = None,
) -> None:
    failures = []
    rollback_targets = list(reversed(mutated))
    if incomplete_purge is not None:
        rollback_targets.insert(0, incomplete_purge)
    for collection_name, collection, snapshot in rollback_targets:
        try:
            rollback_managed_source_rows(
                collection,
                snapshot,
                recovery_path=recovery_path,
                collection_name=collection_name,
                source_identity=receipt.source["identity"],
                receipt_id=receipt.receipt_id,
            )
        except Exception as exc:
            failures.append(exc)
    receipt.discard_pending_invalidations()
    if not failures:
        try:
            receipt.store.discard_rewrite_recovery(
                receipt.source["identity"],
                receipt.receipt_id,
                collections=collections,
            )
        except Exception as exc:
            failures.append(exc)
    if failures:
        error = ReceiptError(
            f"managed source rollback failed: {_exception_label(failures[0])}"
            + (f" (+{len(failures) - 1} more)" if len(failures) > 1 else "")
        )
        error.rollback_failures = tuple(failures)
        raise error from failures[0]


def _report_failed_rollback(
    receipt: SourceWriteReceiptSession,
    rollback_exc: ReceiptError,
    purge_exc: BaseException,
    *,
    stage: str,
) -> None:
    """Keep the original failure visible when a rollback also fails.

    The message text goes to stderr and the exception notes only. The FAIL record
    carries exception types and a fixed diagnostic id, never message text, not even as
    a digest of it. Writing to stderr is best effort: a broken stderr must not hide
    either error or skip the receipt.
    """
    try:
        print(
            f"mempalace: managed source write failed at stage {stage}: "
            f"{_exception_label(purge_exc)}",
            file=sys.stderr,
            flush=True,
        )
    except Exception:  # noqa: BLE001 - reporting must never replace the failure it reports
        pass
    failures = getattr(rollback_exc, "rollback_failures", ()) or ()
    rollback_types = [_exception_type_name(failure) for failure in failures[:1]]
    add_note = getattr(rollback_exc, "add_note", None)
    if add_note is not None:
        add_note(f"original failure at stage {stage}: {_exception_label(purge_exc)}")
    if failures and failures[0] is not purge_exc and failures[0].__cause__ is None:
        # Keep both tracebacks reachable: purge failure -> rollback failure -> wrapper.
        failures[0].__cause__ = purge_exc
    receipt.fail(
        rollback_exc,
        stage="rollback-existing",
        cause_types=[_exception_type_name(purge_exc), *rollback_types],
        diagnostic_id=ROLLBACK_FAILED_DIAGNOSTIC_ID,
    )


def _write_drawer_batches(
    collection,
    chunks: list,
    *,
    wing: str,
    room: str,
    source_file: str,
    agent: str,
    receipt: Optional[SourceWriteReceiptSession],
    source_mtime,
    source_dir_ino,
    source_encoding: str,
    content_date,
    content_date_source,
) -> tuple[int, list]:
    """Upsert ``chunks`` as drawers in batches; return the count and metadatas."""
    drawers_added = 0
    written_metas: list = []
    for batch_start in range(0, len(chunks), DRAWER_UPSERT_BATCH_SIZE):
        batch_docs: list = []
        batch_ids: list = []
        batch_metas: list = []
        for chunk in chunks[batch_start : batch_start + DRAWER_UPSERT_BATCH_SIZE]:
            drawer_id = make_drawer_id_from_chunk(wing, room, source_file, chunk["chunk_index"])
            chunk_content = chunk["content"]
            metadata = _build_drawer_metadata(
                wing,
                room,
                source_file,
                chunk["chunk_index"],
                agent,
                chunk_content,
                source_mtime,
                line_start=chunk.get("line_start"),
                line_end=chunk.get("line_end"),
                content_date=content_date,
                content_date_source=content_date_source,
                source_dir_ino=source_dir_ino,
                source_encoding=source_encoding,
            )
            # Upstream completeness marker (#21): every drawer names how many
            # chunks its file produced, so readers can tell a whole file apart
            # from one cut short.
            metadata["chunk_total"] = len(chunks)
            batch_docs.append(chunk_content)
            batch_ids.append(drawer_id)
            batch_metas.append(metadata)
            written_metas.append(metadata)
        batch = {
            "documents": batch_docs,
            "ids": batch_ids,
            "metadatas": batch_metas,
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
                local_path=True,
            )
        drawers_added += len(batch_docs)
    return drawers_added, written_metas


def _drop_stale_aaak(aaak_col, mutated, chunks, *, wing, room, source_file) -> None:
    """Drop AAAK summaries of every drawer id this source had or now has.

    They may quote text the file no longer has. Only the drawer snapshot's
    ids are drawer ids; closet snapshots are skipped.
    """
    if aaak_col is None:
        return
    prior_ids = []
    for name, _col, snapshot in mutated:
        if name == "drawers":
            prior_ids.extend(getattr(snapshot, "ids", None) or [])
    new_ids = [make_drawer_id_from_chunk(wing, room, source_file, c["chunk_index"]) for c in chunks]
    drawers_removed(
        None,
        aaak_ids=list(dict.fromkeys([*prior_ids, *new_ids])),
        aaak_source=source_file,
        aaak_col=aaak_col,
    )


def _persist_file_chunks(
    *,
    collection,
    closets_col,
    source_file: str,
    content: str,
    chunks: list,
    wing: str,
    room: str,
    agent: str,
    receipt: Optional[SourceWriteReceiptSession],
    lock_held: bool = False,
    source_aliases: tuple[str, ...] = (),
    source_mtime: Optional[float] = None,
    source_encoding: str = "utf-8",
    source_dir_ino: Optional[str] = None,
    aaak_col=None,
) -> tuple[int, bool]:
    """Serialize the purge, drawer batches, and derived closet rebuild.

    Drawers carry upstream's per-chunk provenance (line span, content date,
    source directory identity, encoding). ``aaak_col``: after a successful
    re-file, the AAAK summaries of every drawer id this source had or now has
    are dropped, since they may quote text the file no longer has.
    """
    lock_context = nullcontext() if lock_held else mine_lock(os.path.normcase(source_file))
    with lock_context:
        if receipt is None:
            if file_already_mined(collection, source_file, check_mtime=True):
                return 0, True
        elif _reuse_verified_receipt(
            receipt,
            collection,
            closets_col,
            source_file=source_file,
            source_aliases=source_aliases,
        ):
            return 0, True

        prior = _current_prior_receipt(receipt) if receipt is not None else None
        if receipt is not None and prior is not None:
            _supersede_prior_receipt(receipt, prior)

        mutated: list[tuple[str, object, object]] = []
        incomplete_purge: Optional[tuple[str, object, object]] = None
        recovery_path = None
        stage = "snapshot-existing"
        try:
            snapshots: list[tuple[str, object, object]] = []
            recovery_snapshots = {}
            if receipt is not None:
                receipt.running("snapshotting-existing")
                drawer_snapshot = snapshot_managed_source_rows(
                    collection,
                    source_file=source_file,
                    source_identity=receipt.source["identity"],
                    local_path=True,
                    source_aliases=source_aliases,
                )
                snapshots.append(("drawers", collection, drawer_snapshot))
                recovery_snapshots["drawers"] = drawer_snapshot
                if closets_col is not None:
                    closet_snapshot = snapshot_managed_source_rows(
                        closets_col,
                        source_file=source_file,
                        source_identity=receipt.source["identity"],
                        local_path=True,
                        source_aliases=source_aliases,
                    )
                    snapshots.append(("closets", closets_col, closet_snapshot))
                    recovery_snapshots["closets"] = closet_snapshot
                recovery_path = receipt.store.prepare_rewrite_recovery(
                    session=receipt,
                    snapshots=recovery_snapshots,
                    source_file=source_file,
                    local_path=True,
                    source_aliases=source_aliases,
                    previous_receipt=prior,
                )
                receipt.running("recovery-prepared")
                receipt.running("purging-existing")

            stage = "purge-existing-drawers"
            if receipt is None:
                try:
                    collection.delete(where={"source_file": source_file})
                except Exception:
                    pass
            else:
                drawer_snapshot = snapshots[0][2]
                incomplete_purge = ("drawers", collection, drawer_snapshot)
                purge_managed_source_snapshot(
                    collection,
                    drawer_snapshot,
                    recovery_path=recovery_path,
                    collection_name="drawers",
                    source_file=source_file,
                    source_identity=receipt.source["identity"],
                    local_path=True,
                    source_aliases=source_aliases,
                )
                incomplete_purge = None
                mutated.append(("drawers", collection, drawer_snapshot))

            if receipt is not None and closets_col is not None:
                stage = "purge-existing-closets"
                closet_snapshot = snapshots[1][2]
                incomplete_purge = ("closets", closets_col, closet_snapshot)
                purge_managed_source_snapshot(
                    closets_col,
                    closet_snapshot,
                    recovery_path=recovery_path,
                    collection_name="closets",
                    source_file=source_file,
                    source_identity=receipt.source["identity"],
                    local_path=True,
                    source_aliases=source_aliases,
                )
                incomplete_purge = None
                mutated.append(("closets", closets_col, closet_snapshot))

            if source_mtime is None:
                try:
                    source_mtime = os.path.getmtime(source_file)
                except OSError:
                    source_mtime = None
            file_content_date, file_content_date_source = _extract_content_date_with_source(
                source_file, content
            )

            stage = "write-drawers"
            if receipt is not None:
                receipt.running("writing-drawers")
            drawers_added, written_metas = _write_drawer_batches(
                collection,
                chunks,
                wing=wing,
                room=room,
                source_file=source_file,
                agent=agent,
                receipt=receipt,
                source_mtime=source_mtime,
                source_dir_ino=source_dir_ino,
                source_encoding=source_encoding,
                content_date=file_content_date,
                content_date_source=file_content_date_source,
            )

            if closets_col is not None and drawers_added > 0:
                drawer_ids = [
                    make_drawer_id_from_chunk(wing, room, source_file, c["chunk_index"])
                    for c in chunks
                ]
                closet_lines = build_closet_lines(
                    source_file,
                    drawer_ids,
                    content,
                    wing,
                    room,
                    drawer_metas=written_metas,
                )
                closet_id_base = (
                    f"closet_{wing}_{room}_{hashlib.sha256(source_file.encode()).hexdigest()[:24]}"
                )
                entities = _extract_entities_for_metadata(content)
                closet_meta = {
                    "wing": wing,
                    "room": room,
                    "source_file": source_file,
                    "drawer_count": drawers_added,
                    "filed_at": utc_now_iso(),
                    "normalize_version": NORMALIZE_VERSION,
                }
                if entities:
                    closet_meta["entities"] = entities
                if receipt is None:
                    purge_file_closets(closets_col, source_file)
                    closet_writer = closets_col
                else:
                    stage = "write-closets"
                    receipt.running("writing-closets")
                    closet_writer = _ReceiptedCollectionWriter(
                        closets_col,
                        receipt,
                        source_file,
                        collection_name="closets",
                        kind="closet",
                    )
                upsert_closet_lines(closet_writer, closet_id_base, closet_lines, closet_meta)

            if receipt is not None:
                receipt.set_expected(drawers=len(chunks), items=len(receipt.outputs))
                if prior is not None:
                    receipt.record_invalidation(prior, reason="source-rewrite-purge")
                stage = "complete"
                receipt.complete()
                receipt.store.finalize_rewrite_recovery(
                    receipt.source["identity"],
                    receipt.receipt_id,
                    collections={
                        "drawers": collection,
                        **({"closets": closets_col} if closets_col is not None else {}),
                    },
                )
        except BaseException as exc:
            if receipt is not None and receipt.state not in {"COMPLETE", "ABORT", "FAIL"}:
                if mutated or incomplete_purge is not None:
                    try:
                        _rollback_file_mutations(
                            receipt,
                            mutated,
                            recovery_path=recovery_path,
                            collections={
                                "drawers": collection,
                                **({"closets": closets_col} if closets_col is not None else {}),
                            },
                            incomplete_purge=incomplete_purge,
                        )
                    except ReceiptError as rollback_exc:
                        _report_failed_rollback(receipt, rollback_exc, exc, stage=stage)
                        raise rollback_exc
                if isinstance(exc, Exception):
                    receipt.fail(exc, stage=stage)
                    if stage.startswith("purge-existing") and not isinstance(exc, ReceiptError):
                        # Upstream contract: a failed stale-drawer purge is a per-file
                        # error the mine counts. The rollback above restored every
                        # captured row and the receipt is FAIL, so the next mine
                        # retries this source.
                        raise StaleDrawerPurgeFailed(
                            f"stale-drawer purge failed; source left as it was: {exc}"
                        ) from exc
            raise
    _drop_stale_aaak(aaak_col, mutated, chunks, wing=wing, room=room, source_file=source_file)
    return drawers_added, False


def _complete_zero_output(
    *,
    receipt: SourceWriteReceiptSession,
    collection,
    closets_col,
    source_file: str,
    lock_held: bool = False,
    source_aliases: tuple[str, ...] = (),
) -> None:
    """Purge every prior representation before asserting managed zero output."""
    receipt.set_expected(drawers=0)
    lock_context = nullcontext() if lock_held else mine_lock(os.path.normcase(source_file))
    with lock_context:
        if _reuse_verified_receipt(
            receipt,
            collection,
            closets_col,
            source_file=source_file,
            source_aliases=source_aliases,
        ):
            return

        prior = _current_prior_receipt(receipt)
        if prior is not None:
            _supersede_prior_receipt(receipt, prior)

        mutated: list[tuple[str, object, object]] = []
        incomplete_purge: Optional[tuple[str, object, object]] = None
        recovery_path = None
        stage = "snapshot-existing"
        try:
            receipt.running("snapshotting-existing")
            drawer_snapshot = snapshot_managed_source_rows(
                collection,
                source_file=source_file,
                source_identity=receipt.source["identity"],
                local_path=True,
                source_aliases=source_aliases,
            )
            closet_snapshot = None
            if closets_col is not None:
                closet_snapshot = snapshot_managed_source_rows(
                    closets_col,
                    source_file=source_file,
                    source_identity=receipt.source["identity"],
                    local_path=True,
                    source_aliases=source_aliases,
                )

            recovery_snapshots = {"drawers": drawer_snapshot}
            if closet_snapshot is not None:
                recovery_snapshots["closets"] = closet_snapshot
            recovery_path = receipt.store.prepare_rewrite_recovery(
                session=receipt,
                snapshots=recovery_snapshots,
                source_file=source_file,
                local_path=True,
                source_aliases=source_aliases,
                previous_receipt=prior,
            )
            receipt.running("recovery-prepared")

            receipt.running("purging-existing")
            stage = "purge-existing-drawers"
            incomplete_purge = ("drawers", collection, drawer_snapshot)
            purge_managed_source_snapshot(
                collection,
                drawer_snapshot,
                recovery_path=recovery_path,
                collection_name="drawers",
                source_file=source_file,
                source_identity=receipt.source["identity"],
                local_path=True,
                source_aliases=source_aliases,
            )
            incomplete_purge = None
            mutated.append(("drawers", collection, drawer_snapshot))
            if closets_col is not None:
                stage = "purge-existing-closets"
                incomplete_purge = ("closets", closets_col, closet_snapshot)
                purge_managed_source_snapshot(
                    closets_col,
                    closet_snapshot,
                    recovery_path=recovery_path,
                    collection_name="closets",
                    source_file=source_file,
                    source_identity=receipt.source["identity"],
                    local_path=True,
                    source_aliases=source_aliases,
                )
                incomplete_purge = None
                mutated.append(("closets", closets_col, closet_snapshot))

            if prior is not None:
                receipt.record_invalidation(prior, reason="source-zero-output-purge")
            stage = "complete"
            receipt.complete(disposition="ZERO_OUTPUT")
            receipt.store.finalize_rewrite_recovery(
                receipt.source["identity"],
                receipt.receipt_id,
                collections={
                    "drawers": collection,
                    **({"closets": closets_col} if closets_col is not None else {}),
                },
            )
        except BaseException as exc:
            if receipt.state not in {"COMPLETE", "ABORT", "FAIL"}:
                if mutated or incomplete_purge is not None:
                    try:
                        _rollback_file_mutations(
                            receipt,
                            mutated,
                            recovery_path=recovery_path,
                            collections={
                                "drawers": collection,
                                **({"closets": closets_col} if closets_col is not None else {}),
                            },
                            incomplete_purge=incomplete_purge,
                        )
                    except ReceiptError as rollback_exc:
                        _report_failed_rollback(receipt, rollback_exc, exc, stage=stage)
                        raise rollback_exc
                if isinstance(exc, Exception):
                    receipt.fail(exc, stage=stage)
            raise


def _current_prior_receipt(receipt: SourceWriteReceiptSession) -> Optional[dict]:
    """Resolve the latest predecessor after acquiring the per-source lock."""
    return receipt.store.find_current(receipt.source["identity"]) or receipt.previous_complete


def _supersede_prior_receipt(
    receipt: SourceWriteReceiptSession,
    prior: dict,
) -> None:
    reason = (
        "source-version-changed"
        if prior.get("source", {}).get("version_hash") != receipt.source["version_hash"]
        else "representation-or-config-changed"
    )
    receipt.supersede(prior, reason=reason)


def _reuse_verified_receipt(
    receipt: SourceWriteReceiptSession,
    collection,
    closets_col=None,
    *,
    source_file: str,
    source_aliases: tuple[str, ...] = (),
) -> bool:
    """Reuse content only after rebinding every row to the new receipt."""
    prior = receipt.store.find_current(
        receipt.source["identity"],
        content_hash=receipt.source["content_hash"],
        version_digest=receipt.source["version_hash"],
        config_digest=receipt.run.config_digest,
    )
    if prior is None:
        return False
    output_collections = {
        item.get("collection") for item in prior.get("outputs", {}).get("identities", [])
    }
    if "closets" in output_collections and closets_col is None:
        raise ReceiptIdentityError(
            "managed project receipt includes closets but no closet collection was supplied"
        )
    if (
        closets_col is not None
        and prior.get("disposition") != "ZERO_OUTPUT"
        and "drawers" in output_collections
        and "closets" not in output_collections
    ):
        return False
    try:
        collections = {"drawers": collection}
        if closets_col is not None:
            collections["closets"] = closets_col
        result = verify_receipt(
            prior,
            collections=collections,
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
        collections=collections,
        source_file=source_file,
        local_path=True,
        source_aliases=source_aliases,
    )
    return True


# =============================================================================
# SCAN PROJECT
# =============================================================================


def scan_project(
    project_dir: str,
    respect_gitignore: bool = True,
    include_ignored: list = None,
    policy: Optional[ExclusionPolicy] = None,
    exclude_patterns: list = None,
) -> list:
    """Return list of all readable file paths under ``project_dir``.

    ``policy`` is the resolved mine-time exclusion policy (fork). When omitted the
    project's own ``mempalace.yaml`` ``exclude:`` block is read, falling back
    to the documented defaults — so a caller that only knows the directory
    still gets the same file set the mine will use. ``exclude_patterns`` are
    upstream's gitignore-style ``exclude_patterns`` from ``mempalace.yaml``;
    both apply.

    Skips symlinks and oversized files. Each skipped symlink is logged to
    ``sys.stderr`` with a ``  SKIP: <relative-path> (symlink)`` line so the
    caller can tell why a directory looks empty after walking.

    When ``respect_gitignore`` is set, both per-directory ``.gitignore``
    files AND the repository-level ``<project>/.git/info/exclude`` are
    honoured (see :func:`load_repo_exclude_matcher`). Known build/cache
    directories and Claude Code worktree locations (``.worktrees/``,
    ``.claude/worktrees/``) are always pruned via :func:`should_skip_dir`,
    independent of ``respect_gitignore``. Directory and file order is
    deterministic (case-folded, then exact), which resumable manifests rely on.
    """
    project_path = Path(project_dir).expanduser().resolve()
    active_policy = policy if policy is not None else resolve_mine_exclusion_policy(project_dir)
    files = []
    active_matchers = []
    matcher_cache = {}
    include_paths = normalize_include_paths(include_ignored)
    exclude_matcher = GitignoreMatcher.from_patterns(project_path, exclude_patterns or [])

    # Honour the repo-level ``.git/info/exclude`` across the whole tree. It is
    # anchored at the project root, so it survives the per-directory pruning
    # of per-directory matchers below (those are dropped as we descend past
    # their directory, but the root matcher stays because the root is always
    # an ancestor). Only applies under gitignore, matching ``.gitignore``.
    if respect_gitignore:
        repo_exclude_matcher = load_repo_exclude_matcher(project_path, matcher_cache)
        if repo_exclude_matcher is not None:
            active_matchers.append(repo_exclude_matcher)

    for root, dirs, filenames in os.walk(project_path):
        root_path = Path(root)

        if respect_gitignore:
            active_matchers = [
                matcher
                for matcher in active_matchers
                if root_path == matcher.base_dir or matcher.base_dir in root_path.parents
            ]
            current_matcher = load_gitignore_matcher(root_path, matcher_cache)
            if current_matcher is not None:
                active_matchers.append(current_matcher)

        dirs[:] = sorted(
            [
                d
                for d in dirs
                if is_force_included(root_path / d, project_path, include_paths)
                or not should_skip_dir(root_path / d, active_policy)
            ],
            key=lambda value: (os.path.normcase(value), value),
        )
        if respect_gitignore and active_matchers:
            dirs[:] = sorted(
                [
                    d
                    for d in dirs
                    if is_force_included(root_path / d, project_path, include_paths)
                    or not is_gitignored(root_path / d, active_matchers, is_dir=True)
                ],
                key=lambda value: (os.path.normcase(value), value),
            )
        if exclude_matcher:
            dirs[:] = [
                d
                for d in dirs
                if is_force_included(root_path / d, project_path, include_paths)
                or exclude_matcher.matches(root_path / d, is_dir=True) is not True
            ]

        for filename in sorted(
            filenames,
            key=lambda value: (os.path.normcase(value), value),
        ):
            filepath = root_path / filename
            force_include = is_force_included(filepath, project_path, include_paths)
            exact_force_include = is_exact_force_include(filepath, project_path, include_paths)

            if not force_include and active_policy.excludes_file(filename):
                continue
            if filepath.suffix.lower() not in READABLE_EXTENSIONS and not exact_force_include:
                continue
            if respect_gitignore and active_matchers and not force_include:
                if is_gitignored(filepath, active_matchers, is_dir=False):
                    continue
            # Skip files matching project-level exclude_patterns (mempalace.yaml).
            # force_include paths bypass this check so callers can selectively
            # re-include files that would otherwise be excluded.
            if (
                not force_include
                and exclude_matcher
                and exclude_matcher.matches(filepath, is_dir=False)
            ):
                continue
            # Skip symlinks — prevents following links to /dev/urandom, etc.
            if filepath.is_symlink():
                rel = filepath.relative_to(project_path).as_posix()
                try:
                    print(f"  SKIP: {rel} (symlink)", file=sys.stderr)
                except OSError:
                    pass
                continue
            # Skip files exceeding size limit, or those whose stat() raises
            # (permission denied, racing delete, broken symlink that survived
            # the earlier is_symlink check). Both branches log to stderr to
            # match the SKIP: (symlink) line above, so no file is dropped
            # here without a word.
            try:
                file_stat = filepath.stat()
                # Reject anything that is not a regular file before it can
                # reach a reader. os.walk lists FIFOs, sockets and device
                # nodes as plain filenames and the extension filter above
                # decides by name, so ``notes.md`` can be a named pipe.
                # stat() itself never blocks on one; opening it can.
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
                # Prefer ``exc.strerror`` so the path isn't duplicated in the
                # output (PermissionError stringifies to
                # ``[Errno 13] Permission denied: '<path>'`` and the path is
                # already in the SKIP prefix). Falls back to the default repr
                # when strerror is unset.
                print(
                    f"  SKIP: {filepath.name} (stat error: {exc.strerror or exc})",
                    file=sys.stderr,
                )
                continue
            files.append(filepath)
    return sorted(
        files,
        key=lambda path: (
            os.path.normcase(path.relative_to(project_path).as_posix()),
            path.relative_to(project_path).as_posix(),
        ),
    )


def _plan_gitignore_matchers(
    project_path: Path,
    root_path: Path,
    matcher_cache: dict,
) -> list:
    """Rebuild one directory's matcher chain without mutable traversal state."""
    relative = root_path.relative_to(project_path)
    directories = [project_path]
    cursor = project_path
    for part in relative.parts:
        cursor = cursor / part
        directories.append(cursor)
    return [
        matcher
        for directory in directories
        for matcher in [load_gitignore_matcher(directory, matcher_cache)]
        if matcher is not None
    ]


def _discover_plan_directory(
    *,
    project_path: Path,
    relative_dir: str,
    respect_gitignore: bool,
    include_paths: list,
    excluded_artifacts: set[Path],
    matcher_cache: dict,
    policy: ExclusionPolicy,
    exclude_matcher=None,
) -> tuple[list[str], list[str]]:
    root_path = (project_path / relative_dir).resolve()
    try:
        root_path.relative_to(project_path)
    except ValueError as exc:
        raise MinePlanError("mine plan directory escapes the project root") from exc
    active_matchers = (
        _plan_gitignore_matchers(project_path, root_path, matcher_cache)
        if respect_gitignore
        else []
    )
    try:
        entries = sorted(
            list(os.scandir(root_path)),
            key=lambda entry: (os.path.normcase(entry.name), entry.name),
        )
    except OSError as exc:
        raise MineManifestDrift("source directory became unreadable during planning") from exc

    child_dirs: list[str] = []
    files: list[str] = []
    for entry in entries:
        path = Path(entry.path)
        force_include = is_force_included(path, project_path, include_paths)
        exact_force_include = is_exact_force_include(path, project_path, include_paths)
        try:
            is_directory = entry.is_dir(follow_symlinks=False)
            is_file = entry.is_file(follow_symlinks=False)
        except OSError as exc:
            raise MineManifestDrift("source changed during plan discovery") from exc
        if is_directory:
            if not force_include and should_skip_dir(path, policy):
                continue
            if (
                not force_include
                and exclude_matcher
                and exclude_matcher.matches(path, is_dir=True) is True
            ):
                continue
            if (
                respect_gitignore
                and active_matchers
                and not force_include
                and is_gitignored(path, active_matchers, is_dir=True)
            ):
                continue
            child_dirs.append(path.relative_to(project_path).as_posix())
            continue
        if not is_file:
            continue
        if not force_include and policy.excludes_file(entry.name):
            continue
        if not force_include and exclude_matcher and exclude_matcher.matches(path, is_dir=False):
            continue
        if path.suffix.lower() not in READABLE_EXTENSIONS and not exact_force_include:
            continue
        if (
            respect_gitignore
            and active_matchers
            and not force_include
            and is_gitignored(path, active_matchers, is_dir=False)
        ):
            continue
        if path.resolve() in excluded_artifacts:
            continue
        try:
            if path.stat().st_size > MAX_FILE_SIZE:
                continue
        except OSError as exc:
            raise MineManifestDrift("source changed during plan discovery") from exc
        files.append(path.relative_to(project_path).as_posix())
    return child_dirs, files


def build_resumable_source_manifest(
    *,
    project_path: Path,
    contract: Mapping,
    plan_progress_jsonl: str,
    respect_gitignore: bool,
    include_ignored: list,
    excluded_artifacts: set[Path],
    limit: int,
    policy: Optional[ExclusionPolicy] = None,
    exclude_patterns: Optional[list] = None,
) -> dict:
    """Resume directory discovery and byte hashing from a fsynced per-file cursor.

    The active exclusion policy is bound through ``contract`` (which carries
    its digest), so a plan discovered under one policy can never be resumed
    under another.
    """
    include_paths = normalize_include_paths(include_ignored)
    active_policy = policy if policy is not None else default_exclusion_policy()
    identity = {
        "schema": "mempalace-mine-plan-identity/v1",
        "project_identity": sha256_bytes(os.path.normcase(str(project_path)).encode("utf-8")),
        "contract": dict(contract),
        "respect_gitignore": bool(respect_gitignore),
        "include_ignored": sorted(include_paths),
        "limit": int(limit),
        "excluded_artifacts": sorted(
            path.relative_to(project_path).as_posix()
            for path in excluded_artifacts
            if path == project_path or project_path in path.parents
        ),
    }
    matcher_cache: dict = {}
    exclude_matcher = GitignoreMatcher.from_patterns(project_path, exclude_patterns or [])
    with mine_lock(os.path.normcase(str(Path(plan_progress_jsonl).resolve()))):
        journal = MinePlanJournal(plan_progress_jsonl, identity=identity)
        state = journal.replay()
        while state["pending_dirs"]:
            relative_dir = state["pending_dirs"][0]
            discovery = state["discovered"].get(relative_dir)
            if discovery is None:
                child_dirs, files = _discover_plan_directory(
                    project_path=project_path,
                    relative_dir=relative_dir,
                    respect_gitignore=respect_gitignore,
                    include_paths=include_paths,
                    excluded_artifacts=excluded_artifacts,
                    matcher_cache=matcher_cache,
                    policy=active_policy,
                    exclude_matcher=exclude_matcher,
                )
                journal.append(
                    "directory-discovered",
                    {
                        "relative_dir": relative_dir,
                        "child_dirs": child_dirs,
                        "files": files,
                    },
                )
                discovery = {"child_dirs": child_dirs, "files": files}
                state["discovered"][relative_dir] = discovery
            for relative_path in discovery["files"]:
                if relative_path in state["described"]:
                    continue
                path = (project_path / relative_path).resolve()
                descriptor = source_descriptor(
                    path=path,
                    relative_path=relative_path,
                    normalized_path=os.path.normcase(relative_path).replace("\\", "/"),
                )
                journal.append(
                    "file-described",
                    {
                        "relative_dir": relative_dir,
                        "relative_path": relative_path,
                        "descriptor": descriptor,
                    },
                )
                state["described"][relative_path] = descriptor
            journal.append("directory-complete", {"relative_dir": relative_dir})
            state["completed"].add(relative_dir)
            state["pending_dirs"].pop(0)
            state["pending_dirs"].extend(discovery["child_dirs"])

        descriptors = sorted(
            state["described"].values(),
            key=lambda item: (item["normalized_path"], item["relative_path"]),
        )
        if limit > 0:
            descriptors = descriptors[:limit]
        return build_source_manifest_from_descriptors(
            project_path=project_path,
            descriptors=descriptors,
            contract=contract,
        )


# =============================================================================
# The project mine
# =============================================================================


def _project_run_config(
    *,
    wing: str,
    rooms: list,
    respect_gitignore: bool,
    include_ignored: list,
    limit: int,
    chunk_size: Optional[int] = None,
    chunk_overlap: Optional[int] = None,
) -> dict:
    return {
        "pipeline": "filesystem",
        "wing": wing,
        "rooms": rooms,
        "normalize_version": NORMALIZE_VERSION,
        "chunk_size": CHUNK_SIZE if chunk_size is None else chunk_size,
        "chunk_overlap": CHUNK_OVERLAP if chunk_overlap is None else chunk_overlap,
        "managed_output_collections": ["closets", "drawers"],
        "respect_gitignore": respect_gitignore,
        "include_ignored": sorted(normalize_include_paths(include_ignored)),
        "limit": limit,
    }


def _source_plan_contract(
    run_config: Mapping,
    *,
    exclusion_policy: Optional[ExclusionPolicy] = None,
    exclude_patterns: Optional[list] = None,
) -> dict:
    """Bind a source plan to the exact configuration that produced it.

    The exclusion policy is bound here (plan contract) rather than in
    ``run_config`` (receipt config digest) on purpose. Exclusions only ever
    *remove* future sources; they never change how an already-ingested
    source was chunked or stored. Binding here makes a manifest built under
    one policy unusable under another — the safety property we want —
    without invalidating every existing per-source write receipt and forcing
    a palace-wide re-mine of content that is already correct (#36).
    """
    policy = exclusion_policy if exclusion_policy is not None else default_exclusion_policy()
    return {
        "mode": "project",
        "parser": "filesystem",
        "receipt_config_digest": config_hash(run_config),
        "miner_revision": miner_revision(__file__),
        "exclusion_policy_digest": policy.digest(),
        # Upstream mempalace.yaml ``exclude_patterns``: bound only when set, so
        # manifests built before the merge stay resumable.
        **({"exclude_patterns": list(exclude_patterns)} if exclude_patterns else {}),
    }


def _verify_manifest_source_receipt(
    *,
    receipt_store: ReceiptStore,
    receipt_run: ManagedRunIdentity,
    filepath: Path,
    item: Mapping,
    collection,
    closets_col,
) -> tuple[dict, object]:
    """Reload and exactly verify the source head before cursor advancement."""
    source_identity = receipt_store.source_identity(str(filepath), local_path=True)
    receipt = receipt_store.find_current_read_only(
        source_identity,
        content_hash=item["content_hash"],
        version_digest=item["content_hash"],
        config_digest=receipt_run.config_digest,
    )
    if receipt is None or receipt.get("state") != "COMPLETE":
        raise MineProgressJournalError(
            f"source index {item['index']} has no matching terminal managed receipt"
        )
    if receipt.get("disposition") not in {"WRITE", "UNCHANGED", "ZERO_OUTPUT"}:
        raise MineProgressJournalError(
            f"source index {item['index']} has an unsupported terminal disposition"
        )
    try:
        verification = verify_receipt(
            receipt,
            collections={"drawers": collection, "closets": closets_col},
            current_source_content_hash=item["content_hash"],
            store=receipt_store,
        )
    except (ReceiptVerificationError, ReceiptIdentityError, ValueError) as exc:
        raise MineProgressJournalError(
            f"source index {item['index']} terminal receipt could not be verified"
        ) from exc
    if verification.status != "represented":
        raise MineProgressJournalError(
            f"source index {item['index']} terminal receipt is not represented"
        )
    return receipt, verification


def _verify_progress_prefix_against_palace(
    *,
    progress: MineProgressJournal,
    receipt_store: ReceiptStore,
    receipt_run: ManagedRunIdentity,
    project_path: Path,
    manifest_items: list,
    collection,
    closets_col,
    wing: str,
    rooms: list,
    agent: str,
) -> int:
    """Re-prove every persisted cursor entry against the selected palace."""
    from .mine_refresh import PrefixRefreshJournal, refresh_completed_source

    records = progress.records()
    refresh = PrefixRefreshJournal(progress)
    for source_index, record in enumerate(records):
        item = manifest_items[source_index]
        filepath = source_path_for_item(project_path, item)
        expected_identity = receipt_store.source_identity(str(filepath), local_path=True)
        if record["source_identity"] != expected_identity:
            raise MineProgressJournalError(
                "mine progress belongs to a different palace or source identity"
            )
        refresh_completed_source(
            journal=refresh,
            index=source_index,
            filepath=filepath,
            project_path=project_path,
            receipt_store=receipt_store,
            receipt_run=receipt_run,
            collection=collection,
            closets_col=closets_col,
            wing=wing,
            rooms=rooms,
            agent=agent,
        )
    return len(records)


class MineProgressJournalError(MinePlanError):
    """Raised when a terminal per-source receipt cannot authorize progress."""


def _prepare_mine_source_plan(
    *,
    project_path: Path,
    project_dir: str,
    run_config: Mapping,
    limit: int,
    dry_run: bool,
    respect_gitignore: bool,
    include_ignored: list,
    files: Optional[list],
    plan_out: Optional[str],
    plan_progress_jsonl: Optional[str],
    manifest_path: Optional[str],
    start_index: Optional[int],
    progress_jsonl: Optional[str],
    policy: Optional[ExclusionPolicy] = None,
    exclude_patterns: Optional[list] = None,
) -> tuple[dict, list[Path], Optional[MineProgressJournal], int, int]:
    if plan_out and manifest_path:
        raise MinePlanError("--plan-out and --manifest are mutually exclusive")
    if plan_progress_jsonl and not plan_out:
        raise MinePlanError("--plan-progress-jsonl requires --plan-out")
    if start_index is not None and (
        not isinstance(start_index, int) or isinstance(start_index, bool) or start_index < 0
    ):
        raise MinePlanError("--start-index must be a non-negative integer")
    if progress_jsonl and dry_run:
        raise MinePlanError("--progress-jsonl requires a managed non-dry mine")

    active_policy = policy if policy is not None else resolve_mine_exclusion_policy(project_dir)
    plan_contract = _source_plan_contract(
        run_config, exclusion_policy=active_policy, exclude_patterns=exclude_patterns
    )
    if manifest_path:
        manifest = load_source_manifest(manifest_path)
        validate_manifest_context(
            manifest,
            project_path=project_path,
            contract=plan_contract,
        )
    else:
        discovered = files
        excluded_artifacts = {
            Path(path).expanduser().resolve()
            for path in (plan_out, plan_progress_jsonl, progress_jsonl)
            if path
        }
        if files is None and plan_progress_jsonl:
            manifest = build_resumable_source_manifest(
                project_path=project_path,
                contract=plan_contract,
                plan_progress_jsonl=plan_progress_jsonl,
                respect_gitignore=respect_gitignore,
                include_ignored=include_ignored,
                excluded_artifacts=excluded_artifacts,
                limit=limit,
                policy=active_policy,
                exclude_patterns=exclude_patterns,
            )
        else:
            if discovered is None:
                discovered = scan_project(
                    project_dir,
                    respect_gitignore=respect_gitignore,
                    include_ignored=include_ignored,
                    policy=active_policy,
                    exclude_patterns=exclude_patterns,
                )
            elif exclude_patterns:
                discovered = _apply_exclude_patterns_to_prescanned_files(
                    discovered, project_path, exclude_patterns, include_ignored
                )
            discovered = [
                Path(path).expanduser().resolve()
                for path in discovered
                if Path(path).expanduser().resolve() not in excluded_artifacts
            ]
            try:
                discovered = sorted(
                    discovered,
                    key=lambda path: (
                        os.path.normcase(path.relative_to(project_path).as_posix()),
                        path.relative_to(project_path).as_posix(),
                    ),
                )
            except ValueError as exc:
                raise MinePlanError("source plan contains a path outside the project root") from exc
            if limit > 0:
                discovered = discovered[:limit]
            manifest = build_source_manifest(
                project_path=project_path,
                files=discovered,
                contract=plan_contract,
            )
        if plan_out:
            manifest = publish_source_manifest(plan_out, manifest)

    manifest_items = manifest["items"]
    planned_files = [source_path_for_item(project_path, item) for item in manifest_items]
    progress = MineProgressJournal(progress_jsonl, manifest=manifest) if progress_jsonl else None
    verified_prefix = progress.verified_prefix() if progress is not None else 0
    if start_index is not None and start_index != verified_prefix:
        raise MinePlanError("--start-index must equal the contiguous verified progress prefix")
    effective_start = (
        start_index if start_index is not None else (verified_prefix if progress is not None else 0)
    )
    return manifest, planned_files, progress, verified_prefix, effective_start


def mine(
    project_dir: str,
    palace_path: str,
    wing_override: str = None,
    agent: str = "mempalace",
    limit: int = 0,
    dry_run: bool = False,
    respect_gitignore: bool = True,
    include_ignored: list = None,
    files: list = None,
    plan_out: str = None,
    plan_progress_jsonl: str = None,
    manifest_path: str = None,
    start_index: Optional[int] = None,
    progress_jsonl: str = None,
    raise_on_lock_conflict: bool = False,
    report_variants: bool = True,
    max_chunks_per_file: Optional[int] = None,
):
    """Mine a project directory into the palace.

    ``files`` may optionally be a pre-scanned list of file paths from
    :func:`scan_project`. When provided, the corpus walk is skipped — the
    caller (e.g. ``init`` showing a file-count estimate before the mine
    prompt) avoids walking the tree twice. When ``None`` (the default),
    ``mine`` walks the tree itself just like before.

    ``max_chunks_per_file`` overrides the per-file chunk cap (see
    :func:`_resolve_max_chunks_per_file`). ``None`` defers to
    ``MEMPALACE_MAX_CHUNKS_PER_FILE`` or ``MAX_CHUNKS_PER_FILE``; ``0``
    disables the cap entirely.

    A lock conflict prints a notice and returns unless
    ``raise_on_lock_conflict`` (fork); the CLI passes it to render its own
    holder-aware message and exit code.
    """
    try:
        return _mine_locked_or_dry(
            project_dir,
            palace_path,
            wing_override=wing_override,
            agent=agent,
            limit=limit,
            dry_run=dry_run,
            respect_gitignore=respect_gitignore,
            include_ignored=include_ignored,
            files=files,
            plan_out=plan_out,
            plan_progress_jsonl=plan_progress_jsonl,
            manifest_path=manifest_path,
            start_index=start_index,
            progress_jsonl=progress_jsonl,
            raise_on_lock_conflict=raise_on_lock_conflict,
            report_variants=report_variants,
            max_chunks_per_file=max_chunks_per_file,
        )
    finally:
        _cleanup_mine_pid_file()


def _mine_locked_or_dry(
    project_dir,
    palace_path,
    *,
    wing_override,
    agent,
    limit,
    dry_run,
    respect_gitignore,
    include_ignored,
    files,
    plan_out,
    plan_progress_jsonl,
    manifest_path,
    start_index,
    progress_jsonl,
    raise_on_lock_conflict,
    report_variants,
    max_chunks_per_file,
):
    if dry_run:
        return _mine_impl(
            project_dir,
            palace_path,
            wing_override=wing_override,
            agent=agent,
            limit=limit,
            dry_run=dry_run,
            respect_gitignore=respect_gitignore,
            include_ignored=include_ignored,
            files=files,
            plan_out=plan_out,
            plan_progress_jsonl=plan_progress_jsonl,
            manifest_path=manifest_path,
            start_index=start_index,
            progress_jsonl=progress_jsonl,
            report_variants=report_variants,
            max_chunks_per_file=max_chunks_per_file,
        )

    # Upstream: a misspelled embedding model refuses before the palace folder
    # exists. The fork's palace lock captures the palace identity (which
    # creates the folder), so check the configured model first.
    from .config import MempalaceConfig

    _ = MempalaceConfig().embedding_model

    try:
        with managed_write_scope(palace_path, lock_factory=mine_palace_lock):
            return _mine_impl(
                project_dir,
                palace_path,
                wing_override=wing_override,
                agent=agent,
                limit=limit,
                dry_run=dry_run,
                respect_gitignore=respect_gitignore,
                include_ignored=include_ignored,
                files=files,
                plan_out=plan_out,
                plan_progress_jsonl=plan_progress_jsonl,
                manifest_path=manifest_path,
                start_index=start_index,
                progress_jsonl=progress_jsonl,
                report_variants=report_variants,
                max_chunks_per_file=max_chunks_per_file,
            )
    except MineAlreadyRunning:
        if raise_on_lock_conflict:
            raise
        print(
            "mempalace: another `mine` already holds the requested palace; retry later.",
            file=sys.stderr,
        )
        return None


def _project_wing(raw, project_path: Path) -> str:
    """The wing a project config names, safe to store on drawers and print.

    The config can arrive with a cloned repository. A valid name is kept as
    written. A rejected one becomes the one wing slug, and with nothing usable
    the project falls back to the wing it has without a config. Drawers already
    filed under the old spelling stay there. ``wing_aliases`` links the two by
    slug, so a name with no slug (``+++``) stays reachable only by that name or an
    unfiltered search. Only scalars are turned into text, because yaml aliases can
    build a small value whose text form is exponentially large.
    """
    from .config import normalize_wing_name, sanitize_name

    try:
        return sanitize_name(raw, "wing")
    except ValueError:
        pass
    text = str(raw) if isinstance(raw, (str, int, float)) else ""
    wing = normalize_wing_name(text) or normalize_wing_name(project_path.name) or "project"
    shown = ascii(text[:80]) if text else f"of type {type(raw).__name__}"
    print(f"  Invalid wing {shown} in project config: using {ascii(wing)}.", file=sys.stderr)
    return wing


#: How many variant candidates the inline mine advisory prints before
#: truncating. The full list is available from ``mempalace variants``.
VARIANT_ADVISORY_LIMIT = 8


def _variant_advisory_lines(
    project_dir: str,
    config: Optional[Mapping] = None,
    *,
    enabled: bool = True,
) -> list:
    """Build the report-only backup/variant advisory for the mine header.

    Nothing here changes what gets mined. Detection is read-only and must
    never fail a mine, so every error degrades to silence — an advisory that
    could abort an ingest would be worse than no advisory.
    """
    if not enabled:
        return []
    try:
        settings = load_variant_settings(config)
        if not settings["enabled"]:
            return []
        candidates = detect_variant_directories(
            project_dir,
            max_depth=settings["max_depth"],
            policy=resolve_mine_exclusion_policy(project_dir, config),
            globs=settings["globs"],
        )
        if not candidates:
            return []
        return format_variant_report(candidates, limit=VARIANT_ADVISORY_LIMIT)
    except Exception:
        return []


def _process_file_counting_purge_failure(*, journaled: bool, **kwargs) -> tuple:
    """``process_file`` with a failed stale-drawer purge returned as ``"purge_failed"``.

    A failed stale-drawer purge is an error the mine counts, not a skip
    (upstream). The managed rollback left the source as it was and its
    receipt FAIL, so the next mine retries it. A progress-journaled run cannot
    skip an index, so there the error propagates.
    """
    try:
        return process_file(**kwargs)
    except StaleDrawerPurgeFailed as exc:
        print(f"  ! [error] {kwargs['filepath'].name[:50]:50} {exc}", file=sys.stderr)
        if journaled:
            raise
        return 0, None, "purge_failed"


def _mine_impl(
    project_dir: str,
    palace_path: str,
    wing_override: str = None,
    agent: str = "mempalace",
    limit: int = 0,
    dry_run: bool = False,
    respect_gitignore: bool = True,
    include_ignored: list = None,
    files: list = None,
    plan_out: str = None,
    plan_progress_jsonl: str = None,
    manifest_path: str = None,
    start_index: Optional[int] = None,
    progress_jsonl: str = None,
    report_variants: bool = True,
    max_chunks_per_file: Optional[int] = None,
):
    from .config import MempalaceConfig

    writes_at_start = palace_write_serial()
    project_path = Path(project_dir).expanduser().resolve()
    config = load_config(project_dir)
    palace_config = MempalaceConfig()

    cfg_chunk_size = palace_config.chunk_size
    cfg_chunk_overlap = palace_config.chunk_overlap
    cfg_min_chunk_size = palace_config.min_chunk_size

    wing = wing_override or _project_wing(config.get("wing"), project_path)
    rooms = config.get("rooms", [{"name": "general", "description": "All project files"}])
    exclude_patterns = config.get("exclude_patterns", [])
    policy = resolve_mine_exclusion_policy(project_dir, config)
    run_config = _project_run_config(
        wing=wing,
        rooms=rooms,
        respect_gitignore=respect_gitignore,
        include_ignored=include_ignored,
        limit=limit,
        chunk_size=cfg_chunk_size,
        chunk_overlap=cfg_chunk_overlap,
    )
    manifest, files, progress, verified_prefix, effective_start = _prepare_mine_source_plan(
        project_path=project_path,
        project_dir=project_dir,
        run_config=run_config,
        limit=limit,
        dry_run=dry_run,
        respect_gitignore=respect_gitignore,
        include_ignored=include_ignored,
        files=files,
        plan_out=plan_out,
        plan_progress_jsonl=plan_progress_jsonl,
        manifest_path=manifest_path,
        start_index=start_index,
        progress_jsonl=progress_jsonl,
        policy=policy,
        exclude_patterns=exclude_patterns,
    )
    manifest_items = manifest["items"]

    from .embedding import describe_device

    # Resolved before the header: an explicit device torch cannot use warns
    # here, so the warning is printed above the header, not inside it.
    device = describe_device()
    print(f"\n{'=' * 55}")
    print("  MemPalace Mine")
    print(f"{'=' * 55}")
    print(f"  Wing:    {wing}")
    print(f"  Rooms:   {', '.join(r['name'] for r in rooms)}")
    print(f"  Files:   {len(files)}")
    print(f"  Start:   {effective_start}")
    print(f"  Plan:    {manifest['manifest_digest']}")
    if progress is not None and progress.recovered_torn_bytes:
        print(f"  Progress recovery: {progress.recovered_torn_bytes} torn tail byte(s) discarded")
    if not (plan_out or manifest_path or progress_jsonl):
        print(f"  Palace:  {palace_path}")
    print(f"  Device:  {device}")
    if dry_run:
        print("  DRY RUN -- nothing will be filed")
    if not respect_gitignore:
        print("  .gitignore: DISABLED")
    if include_ignored:
        print(f"  Include: {', '.join(sorted(normalize_include_paths(include_ignored)))}")
    print(f"  Exclude: {policy.summary()}")
    for line in _variant_advisory_lines(project_dir, config, enabled=report_variants):
        print(line)
    print(f"{'-' * 55}\n")

    if not dry_run:
        collection = get_collection(palace_path)
        closets_col = get_closets_collection(palace_path)
        receipt_store = ReceiptStore(palace_path)
        receipt_store.reconcile_pending_rewrites({"drawers": collection, "closets": closets_col})
        receipt_run = receipt_store.create_run(
            caller=agent,
            mode="project",
            config=run_config,
        )
        if progress is not None and verified_prefix:
            verified_against_palace = _verify_progress_prefix_against_palace(
                progress=progress,
                receipt_store=receipt_store,
                receipt_run=receipt_run,
                project_path=project_path,
                manifest_items=manifest_items,
                collection=collection,
                closets_col=closets_col,
                wing=wing,
                rooms=rooms,
                agent=agent,
            )
            if verified_against_palace != verified_prefix:
                raise MineProgressJournalError(
                    "mine progress prefix changed during palace verification"
                )
        aaak_col = open_aaak_collection(palace_path)
        # One sqlite pass instead of one get(where=source_file) per file,
        # which costs ~0.1 s each on a 1M-drawer palace. None on
        # other backends: every file then takes the per-file check.
        mined_mtimes = prefetch_complete_mtimes(collection, [str(f) for f in files])
    else:
        collection = None
        closets_col = None
        receipt_store = None
        receipt_run = None
        aaak_col = None
        mined_mtimes = None

    total_drawers = 0
    files_mined = 0
    files_skipped = 0
    files_skipped_chunk_cap = 0
    files_failed: list = []
    files_processed = 0
    last_file = None
    room_counts = defaultdict(int)
    effective_chunk_cap = _resolve_max_chunks_per_file(max_chunks_per_file)

    try:
        for source_index in range(effective_start, len(files)):
            filepath = files[source_index]
            item = manifest_items[source_index]
            display_index = source_index + 1
            collection, closets_col = _yield_and_reopen(palace_path, collection, closets_col)
            try:
                drawers, room, skip_reason = _process_file_counting_purge_failure(
                    journaled=progress is not None,
                    filepath=filepath,
                    project_path=project_path,
                    collection=collection,
                    wing=wing,
                    rooms=rooms,
                    agent=agent,
                    dry_run=dry_run,
                    closets_col=closets_col,
                    receipt_store=receipt_store,
                    receipt_run=receipt_run,
                    expected_source=item,
                    aaak_col=aaak_col,
                    chunk_size=cfg_chunk_size,
                    chunk_overlap=cfg_chunk_overlap,
                    min_chunk_size=cfg_min_chunk_size,
                    # Pass the already-resolved int so ``process_file``'s
                    # ``override is not None`` branch skips the env re-read;
                    # otherwise a malformed env var would emit its warning
                    # per file.
                    max_chunks_per_file=effective_chunk_cap,
                    mined_mtimes=mined_mtimes,
                )
            except KeyboardInterrupt:
                # Re-raise so the outer handler prints the summary; we
                # capture the last-attempted file via last_file below.
                last_file = filepath.name
                raise
            except LegacyReceiptUnreadableError:
                # Fail closed for this source only. The progress journal cannot skip an
                # index, so a progress-journaled run still stops here.
                if progress is not None:
                    raise
                print(
                    f"  ! [{display_index:4}/{len(files)}] source-index:{source_index} "
                    "legacy-receipt-unreadable (source not mined; fails closed)"
                )
                continue
            files_processed += 1
            last_file = filepath.name
            _report_if_legacy_unreadable(
                receipt_store, filepath, display_index, len(files), source_index
            )
            if not dry_run and progress is not None:
                receipt, verification = _verify_manifest_source_receipt(
                    receipt_store=receipt_store,
                    receipt_run=receipt_run,
                    filepath=filepath,
                    item=item,
                    collection=collection,
                    closets_col=closets_col,
                )
                progress.append_verified(
                    source_index=source_index,
                    source_identity=receipt["source"]["identity"],
                    receipt=receipt,
                    represented_count=len(verification.represented),
                )
            # All zero-drawer outcomes increment ``files_skipped`` in both
            # modes so the summary "Files processed" arithmetic and the
            # residual-skip counter stay honest under ``--dry-run`` too. The
            # chunk-cap counter is partitioned out for its dedicated
            # summary line. A file that failed is neither skipped nor mined.
            if skip_reason == "purge_failed":
                files_failed.append(str(filepath))
            elif drawers == 0:
                files_skipped += 1
                if skip_reason == "chunk_cap":
                    files_skipped_chunk_cap += 1
            else:
                total_drawers += drawers
                room_counts[room] += 1
                files_mined += 1
                if not dry_run:
                    if plan_out or manifest_path or progress_jsonl:
                        print(
                            f"  + [{display_index:4}/{len(files)}] "
                            f"source-index:{source_index} +{drawers}"
                        )
                    else:
                        print(
                            f"  + [{display_index:4}/{len(files)}] "
                            f"{filepath.name[:50]:50} +{drawers}"
                        )

        if not dry_run:
            _run_post_mine_analytics(palace_path, wing, collection, writes_at_start)

        _print_mine_summary(
            dry_run=dry_run,
            files_processed=files_processed,
            files_skipped=files_skipped,
            files_skipped_chunk_cap=files_skipped_chunk_cap,
            files_failed=files_failed,
            effective_chunk_cap=effective_chunk_cap,
            total_drawers=total_drawers,
            receipt_store=receipt_store,
            room_counts=room_counts,
        )
    except KeyboardInterrupt:
        # Idempotent re-mine: deterministic drawer IDs mean already-filed
        # drawers upsert to the same row on next run, so partial progress
        # is safe to leave in place. A second Ctrl-C during this print
        # propagates to the default handler — we don't try to catch
        # everything.
        print("\n\n  Mine interrupted.")
        print(f"    files_processed: {files_processed}/{len(files) - effective_start}")
        print(f"    drawers_filed:   {total_drawers}")
        if plan_out or manifest_path or progress_jsonl:
            print("    last_source:     sanitized; inspect the verified cursor")
        else:
            print(f"    last_file:       {last_file or '<none>'}")
        print(
            f"\n  Re-run `mempalace mine {shlex.quote(project_dir)}` to resume — "
            "already-filed drawers are\n  upserted idempotently and will not duplicate.\n"
        )
        sys.exit(130)
    except MineValidationError:
        # End-of-mine FTS5 validation failed. The loop completed
        # successfully; cmd_mine prints the recovery banner. Don't print a
        # "Mine aborted" partial-progress summary here: the mine didn't
        # abort mid-loop, the post-write integrity check did, and the
        # double-banner would mislead the operator.
        raise
    except Exception as exc:
        # Without this, an arbitrary exception (ONNX bad_alloc, chromadb HNSW
        # error, OS fault) propagates and the process exits with no completion
        # banner — the operator sees only the final progress line and assumes
        # the mine succeeded. Print the partial-progress summary the
        # way we do for KeyboardInterrupt, then re-raise so the original
        # traceback still surfaces and the exit code is non-zero.
        print("\n\n  Mine aborted by exception.")
        print(f"    files_processed: {files_processed}/{len(files)}")
        print(f"    drawers_filed:   {total_drawers}")
        print(f"    last_file:       {last_file or '<none>'}")
        print(f"    error:           {type(exc).__name__}: {exc}")
        print(
            f"\n  Re-run `mempalace mine {shlex.quote(project_dir)}` after addressing "
            "the cause — already-filed\n  drawers are upserted idempotently and will "
            "not duplicate.\n"
        )
        raise
    finally:
        # Clean up the hooks-side PID lock if it points at us. A stale
        # entry already fails _pid_alive(), but actively removing the
        # file makes the state observable
        # (callers can stat it) and avoids accidental PID reuse on
        # short-lived test runs. Only remove if the file claims our
        # own PID — never another process's.
        _cleanup_mine_pid_file()

    # After the summary, so the operator still sees what was filed.
    raise_if_files_failed(files_failed, files_processed)


def _run_post_mine_analytics(palace_path, wing, collection, writes_at_start) -> None:
    """Derive tunnels and hallways for ``wing``, then validate the FTS5 index."""
    from .config import MempalaceConfig

    graph_config = MempalaceConfig(palace_path=palace_path)
    # Cross-wing topic tunnels: after every file in this wing has been
    # processed, link this wing to any other wing that shares a
    # confirmed TOPIC label. Out of scope for v1: manifest-dependency
    # overlap, per-topic allow/deny lists, search-result surfacing.
    try:
        tunnels_added = _compute_topic_tunnels_for_wing(wing, config=graph_config)
        if tunnels_added:
            print(f"\n  Topic tunnels: +{tunnels_added} cross-wing link(s)")
    except Exception as e:
        # Tunnel computation must never fail a mine — degrade quietly.
        print(
            f"\n  WARNING: topic tunnel computation skipped — {e}",
            file=sys.stderr,
        )

    # Within-wing hallways: link entities (people, projects, concepts)
    # that co-occur in drawers across this wing's rooms. Mirrors the
    # tunnel-compute fault-tolerance pattern — hallway computation
    # must never fail a mine; it's a derived analytic, not load-bearing
    # for the drawer write that already committed above.
    try:
        hallways_created = compute_hallways_for_wing(wing, col=collection, config=graph_config)
        if hallways_created:
            print(f"\n  Hallways: +{len(hallways_created)} within-wing entity link(s)")
    except Exception as e:
        print(
            f"\n  WARNING: hallway computation skipped — {e}",
            file=sys.stderr,
        )

    # Cross-wing entity tunnels: derived from the hallway records
    # materialized just above. When an entity appears in hallways of
    # this wing AND another wing, a tunnel bridges them. Runs in
    # parallel with topic tunnels — both kinds coexist via
    # ``kind="entity"`` / ``kind="topic"``. Same fault-tolerance
    # pattern: never fail a mine over a derived analytic.
    try:
        entity_tunnels_added = _compute_entity_tunnels_for_wing(wing, config=graph_config)
        if entity_tunnels_added:
            print(f"\n  Entity tunnels: +{entity_tunnels_added} cross-wing entity link(s)")
    except Exception as e:
        print(
            f"\n  WARNING: entity tunnel computation skipped — {e}",
            file=sys.stderr,
        )

    _validate_palace_fts5_after_mine(palace_path, writes_since=writes_at_start)


def _print_mine_summary(
    *,
    dry_run,
    files_processed,
    files_skipped,
    files_skipped_chunk_cap,
    files_failed,
    effective_chunk_cap,
    total_drawers,
    receipt_store,
    room_counts,
) -> None:
    """Print the end-of-mine banner."""
    print(f"\n{'=' * 55}")
    print("  Done.")
    print(f"  Files processed: {files_processed - files_skipped - len(files_failed)}")
    print_files_failed(files_failed)
    # The residual skip bucket label depends on mode: dry-run bypasses
    # the already-mined check, so the only paths producing (0, room,
    # None) under dry_run are OSError / too-short / post-lock re-check
    # (and re-check itself is unreachable when nothing is being
    # written). Outside dry_run, the dominant case is "already filed".
    residual_label = (
        "Files skipped (read error or too short)"
        if dry_run
        else "Files skipped (already filed or other)"
    )
    print(f"  {residual_label}: {max(0, files_skipped - files_skipped_chunk_cap)}")
    if files_skipped_chunk_cap > 0:
        # ``effective_chunk_cap`` is necessarily > 0 here: ``process_file``
        # only emits the ``"chunk_cap"`` skip_reason when its own
        # ``effective_cap > 0`` guard passes (see ``process_file``).
        print(
            f"  Files skipped (chunk cap {effective_chunk_cap}): {files_skipped_chunk_cap} "
            f"(raise via --max-chunks-per-file or MEMPALACE_MAX_CHUNKS_PER_FILE; "
            f"set 0 to disable)"
        )
    print(f"  Drawers filed: {total_drawers}")
    for line in legacy_unreadable_report_lines(receipt_store):
        print(line)
    _print_room_counts(room_counts)
    print('\n  Next: mempalace search "what you\'re looking for"')
    print(f"{'=' * 55}\n")


def _print_room_counts(room_counts) -> None:
    print("\n  By room:")
    for room, count in sorted(room_counts.items(), key=lambda x: x[1], reverse=True):
        print(f"    {room:20} {count} files")


def _yield_and_reopen(palace_path, collection, closets_col):
    """Pass a file boundary, reopening the collections if requests ran in it.

    A request in the hub's handoff may close the backend under these handles
    (a search resets the Chroma caches after a transient index error).
    Reopening returns the cached collection when nothing closed it. A dry run
    holds no collections and gets ``None`` back.
    """
    if not mine_yield_point() or collection is None:
        return collection, closets_col
    return get_collection(palace_path), get_closets_collection(palace_path)


def _cleanup_mine_pid_file() -> None:
    """Remove this process's per-target PID slot on exit.

    Hook-spawned mines receive ``MEMPALACE_MINE_PID_FILE`` in their env
    pointing at the slot the hook claimed for them
    (``~/.mempalace/hook_state/mine_pids/mine_<sha>.pid``). When the
    subprocess exits — cleanly, on error, or via Ctrl-C — it removes its
    own slot so the next hook fire isn't briefly fooled by a stale PID
    before ``_pid_alive`` returns False.

    Only delete the slot if it claims our own PID; any other PID is left
    alone (it could belong to an unrelated mine that just claimed the
    same slot via a stale-reclaim race).
    """
    pid_file_env = os.environ.get("MEMPALACE_MINE_PID_FILE", "")
    if not pid_file_env:
        return
    try:
        pid_file = Path(pid_file_env)
        if not pid_file.exists():
            return
        recorded = pid_file.read_text().strip()
        # PID file format: "{pid} {unix_timestamp}" (the timestamp drives
        # stale-by-age detection).  Old-format files (bare
        # "{pid}") are also handled: split on whitespace and take the
        # first token as the PID.
        pid_token = recorded.split()[0] if recorded else ""
        if pid_token and pid_token.isdigit() and int(pid_token) == os.getpid():
            pid_file.unlink()
    except OSError:
        # Best-effort cleanup; never fail the mine over PID bookkeeping.
        pass


_HOOK_MINE_EXIT_GRACE_SECONDS = 60.0
_HOOK_MINE_EXIT_GRACE_ENV = "MEMPALACE_HOOK_MINE_EXIT_GRACE_SECONDS"
_ACTIVE_EXIT_WATCHDOG = None


class _HookMineExitWatchdog:
    """Handle for an independent process waiting on interpreter shutdown."""

    def __init__(self, process) -> None:
        self.process = process
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        try:
            # Unbuffered, one-byte pipe write: no stdout/stderr locks or flush.
            os.write(self.process.stdin.fileno(), b"S")
        except (OSError, ValueError):
            pass

    def cancel(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            self.process.wait(timeout=5)
        self.process.stdin.close()


def _hook_mine_exit_grace_seconds() -> float:
    import math

    raw = os.environ.get(_HOOK_MINE_EXIT_GRACE_ENV, "").strip()
    if raw:
        try:
            value = float(raw)
            if math.isfinite(value) and value > 0:
                return value
        except ValueError:
            pass
    return float(_HOOK_MINE_EXIT_GRACE_SECONDS)


def _arm_hook_mine_exit_watchdog(exit_code: int = 0) -> Optional[_HookMineExitWatchdog]:
    """Bound hook-mine shutdown with supervision outside this interpreter.

    The helper starts its grace period at interpreter shutdown, before Python
    joins worker threads. It survives native finalization and never writes or
    flushes diagnostic streams. Windows preserves ``exit_code`` on forced
    termination; POSIX reports SIGKILL (a nonzero failure status).

    Manual mines without ``MEMPALACE_MINE_PID_FILE`` remain unaffected.
    """
    global _ACTIVE_EXIT_WATCHDOG

    if not os.environ.get("MEMPALACE_MINE_PID_FILE"):
        return None

    _cleanup_mine_pid_file()

    if _ACTIVE_EXIT_WATCHDOG is not None:
        _ACTIVE_EXIT_WATCHDOG.cancel()

    import atexit
    import threading

    from ._mine_exit_watchdog import start_watchdog

    code = exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else 1
    handle = _HookMineExitWatchdog(start_watchdog(_hook_mine_exit_grace_seconds(), code))
    register_threading_atexit = getattr(threading, "_register_atexit", None)
    if callable(register_threading_atexit):
        try:
            register_threading_atexit(handle.start)
        except RuntimeError:
            handle.start()
    atexit.register(handle.start)
    _ACTIVE_EXIT_WATCHDOG = handle
    return handle


def _compute_topic_tunnels_for_wing(wing: str, config=None) -> int:
    """Drop tunnels between ``wing`` and every other wing that shares
    confirmed topics, honoring the ``topic_tunnel_min_count`` config knob.

    Returns the number of tunnels created or refreshed. Zero means no
    overlap found (or the registry has no ``topics_by_wing`` map yet).
    """
    from .config import MempalaceConfig
    from .palace_graph import topic_tunnels_for_wing

    topics_map = get_topics_by_wing()
    if not topics_map or wing not in topics_map:
        return 0
    cfg = config or MempalaceConfig()
    min_count = cfg.topic_tunnel_min_count
    created = topic_tunnels_for_wing(wing, topics_map, min_count=min_count, config=cfg)
    return len(created)


def _compute_entity_tunnels_for_wing(wing: str, config=None) -> int:
    """Drop tunnels between ``wing`` and every other wing that shares an
    entity via the within-wing hallway primitive.

    Reads each entity's strongest hallway per wing
    (``mempalace.hallways.entity_strength_records``) and materializes
    cross-wing tunnels for any entity that has hallways in this wing AND at
    least one other wing. Tunnels use ``kind="entity"``
    and the synthetic endpoint room ``entity:<name>`` so they're
    distinguishable from explicit and topic tunnels at read time but
    interchangeable with them via the standard ``list_tunnels`` /
    ``follow_tunnels`` API.

    Returns the number of tunnels created or refreshed. Zero means no
    eligible entity exists in this wing yet (or no hallway records do).
    """
    from .hallways import entity_strength_records
    from .palace_graph import entity_tunnels_for_wing

    # Not every hallway of the palace: the tunnels read one strength per
    # (wing, entity), so the store hands over only that.
    hallways = entity_strength_records(config=config)
    if not hallways:
        return 0
    created = entity_tunnels_for_wing(wing, hallways, config=config)
    return len(created)


# =============================================================================
# STATUS
# =============================================================================


def status(palace_path: str):
    """Show what's been filed in the palace.

    Tallies drawers by wing/room directly from ``chroma.sqlite3`` so a routine
    status check never cold-loads the HNSW vector index — a load that costs
    tens of seconds of CPU per call on large palaces. Falls back to the
    ChromaDB client path when the sqlite read is unavailable (missing DB,
    un-bootstrapped collection, or an unexpected schema); the fallback also
    emits the state-specific guidance for absent/empty palaces.
    """
    from .backends.chroma import hnsw_capacity_status
    from .backends.chroma_sqlite import _sqlite_wing_room_counts

    counts = _sqlite_wing_room_counts(palace_path, "mempalace_drawers")
    if counts is not None:
        total, wing_rooms = counts
        _print_status(total, wing_rooms)
        return

    col = _open_collection_or_explain(palace_path)
    if col is None:
        return

    # Preflight HNSW divergence before falling back to the ChromaDB client
    # path: count() on a diverged segment can hit a native SIGSEGV/panic
    # class, which a try/except around count() cannot catch. This fallback
    # only runs when the direct sqlite read above was unavailable, so it's
    # the one place in this function that still touches count() directly.
    capacity_info = hnsw_capacity_status(palace_path, "mempalace_drawers")
    if capacity_info.get("diverged"):
        print(f"\n  HNSW index is diverged: {capacity_info.get('message', '')}")
        print("  Run `mempalace repair --mode from-sqlite --archive-existing` first.")
        return

    # Fast path: single-pass metadata fetch for backends that expose
    # get_all_metadata(). Avoids the O(n^2) offset loop below.
    get_all = getattr(col, "get_all_metadata", None)
    if callable(get_all):
        metas = [m or {} for m in get_all() if not is_bookkeeping(m)]
        wing_rooms: dict = defaultdict(lambda: defaultdict(int))
        for m in metas:
            wing_rooms[m.get("wing", "?")][m.get("room", "?")] += 1
        _print_status(len(metas), wing_rooms)
        return

    # Count by wing and room — paginate to avoid SQLite "too many SQL
    # variables" error on large palaces.
    total = col.count()
    bookkeeping = 0
    wing_rooms: dict = defaultdict(lambda: defaultdict(int))
    batch_size = 5000
    offset = 0
    while offset < total:
        r = col.get(limit=batch_size, offset=offset, include=["metadatas"])
        batch = r["metadatas"]
        if not batch:
            break
        for m in batch:
            if is_bookkeeping(m):
                bookkeeping += 1
                continue
            m = m or {}
            wing_rooms[m.get("wing", "?")][m.get("room", "?")] += 1
        offset += len(batch)

    _print_status(total - bookkeeping, wing_rooms)


def _describe_device_or_none() -> Optional[str]:
    """The embedding device label for status output, or None if it cannot be resolved."""
    from .embedding import describe_device

    try:
        return describe_device()
    except Exception:
        return None


def _print_status(total: int, wing_rooms: dict[str, dict[str, int]]) -> None:
    """Render the wing/room histogram shared by both status code paths."""
    print(f"\n{'=' * 55}")
    print(f"  MemPalace Status -- {total} drawers")
    device = _describe_device_or_none()
    if device:
        print(f"  Device:  {device}")
    print(f"{'=' * 55}\n")
    for wing, rooms in sorted(wing_rooms.items()):
        print(f"  WING: {wing}")
        for room, count in sorted(rooms.items(), key=lambda x: x[1], reverse=True):
            print(f"    ROOM: {room:20} {count:5} drawers")
        print()
    print(f"{'=' * 55}\n")
