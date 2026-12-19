# Loaded into mempalace.cli via exec (see __init__.py). Not a standalone module.
"""Fork-only commands: variants, exclusions, backup-snapshot, warm."""

if __name__ != "mempalace.cli":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.cli")

import json


def cmd_variants(args):
    """Report backup/variant directory candidates for operator confirmation.

    Read-only and report-only by design (#36): this command never excludes,
    deletes, or mines anything. A directory named ``backup`` can hold the
    only surviving copy of something, so the decision stays with the
    operator — confirmed names go into ``exclude.dirs`` in ``mempalace.yaml``.
    """
    from ..mine_exclusions import (
        detect_variant_directories,
        format_variant_report,
        load_variant_settings,
        read_project_config,
        resolve_exclusion_policy,
    )
    from ..miner import SKIP_FILENAMES

    target = os.path.expanduser(args.dir)
    if not os.path.isdir(target):
        print(f"ERROR: Directory not found: {target}", file=sys.stderr)
        sys.exit(2)

    config = read_project_config(target)
    settings = load_variant_settings(config)
    max_depth = args.max_depth if args.max_depth is not None else settings["max_depth"]
    if max_depth < 1:
        print("ERROR: --max-depth must be at least 1", file=sys.stderr)
        sys.exit(2)

    candidates = detect_variant_directories(
        target,
        max_depth=max_depth,
        policy=resolve_exclusion_policy(target, artifact_files=SKIP_FILENAMES),
        globs=settings["globs"],
    )

    if args.json:
        print(
            json.dumps(
                {
                    "schema": "mempalace-variant-candidates/v1",
                    "root": os.path.abspath(target),
                    "max_depth": max_depth,
                    "applied": False,
                    "candidate_count": len(candidates),
                    "candidates": [candidate.to_dict() for candidate in candidates],
                },
                indent=2,
            )
        )
        return

    for line in format_variant_report(candidates):
        print(line)


def cmd_exclusions(args):
    """Print the effective mine-time exclusion policy for a directory."""
    from ..mine_exclusions import read_project_config
    from ..miner import resolve_mine_exclusion_policy

    target = os.path.expanduser(args.dir)
    if not os.path.isdir(target):
        print(f"ERROR: Directory not found: {target}", file=sys.stderr)
        sys.exit(2)

    config = read_project_config(target)
    policy = resolve_mine_exclusion_policy(target, config)
    effective = policy.as_dict()

    if args.json:
        print(
            json.dumps(
                {
                    "root": os.path.abspath(target),
                    "configured": bool(config.get("exclude")),
                    "digest": policy.digest(),
                    "policy": effective,
                },
                indent=2,
            )
        )
        return

    print(f"\n  Effective mine exclusions for {os.path.abspath(target)}")
    print(f"  Source: {'mempalace.yaml exclude: block' if config.get('exclude') else 'defaults'}")
    print(f"  Digest: {policy.digest()}")
    for key in (
        "generated_files",
        "generated_file_globs",
        "generated_dirs",
        "generated_dir_globs",
        "extra_files",
        "extra_file_globs",
        "extra_dirs",
        "extra_dir_globs",
        "allow_files",
        "allow_dirs",
        "artifact_files",
    ):
        values = effective.get(key) or []
        if values:
            print(f"\n  {key} ({len(values)}):")
            print(f"    {', '.join(values)}")
    print(
        "\n  Reverse any default in mempalace.yaml — set `exclude.generated_files: false`\n"
        "  or list individual names under `exclude.allow_files` / `exclude.allow_dirs`.\n"
    )


def cmd_backup_snapshot(args):
    """Clean-client lease + staged consistent snapshot + content identity (#33).

    Recursively tarring a live palace is not crash-consistent: ``chroma.sqlite3``
    is a multi-gigabyte live SQLite database and the HNSW segment files are
    mutated as a group. This command is the safe replacement -- it holds the
    exclusive palace lock every miner and MCP managed write already honors,
    copies the catalog with SQLite's online backup API, copies only the segment
    directories the snapshot's own catalog references, and emits a verifiable
    content-identity receipt. It never mutates the palace.
    """
    import json

    from ..backup_snapshot import (
        PalaceSnapshotError,
        _print,
        stage_palace_snapshot,
        verify_snapshot_receipt,
    )
    from ..snapshot_verification import receipt_verification_exit_code

    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path
    as_json = getattr(args, "json", False)

    try:
        if getattr(args, "verify_receipt", None):
            result = verify_snapshot_receipt(
                args.verify_receipt,
                staged_root=getattr(args, "staged_root", None) or None,
                verify_hashes=not getattr(args, "skip_hash_verification", False),
            )
            _print(result, as_json)
            code = receipt_verification_exit_code(result)
            if code:
                sys.exit(code)
            return

        if not getattr(args, "staging_dir", None):
            print(
                "backup-snapshot requires --staging-dir (an empty directory outside the palace)",
                file=sys.stderr,
            )
            sys.exit(2)

        receipt = stage_palace_snapshot(
            palace_path,
            args.staging_dir,
            use_maintenance_marker=not getattr(args, "no_maintenance_marker", False),
            progress=getattr(args, "progress", False),
        )
    except PalaceSnapshotError as exc:
        if as_json:
            print(
                json.dumps(
                    {
                        "schema": "mempalace-backup-snapshot-receipt/v1",
                        "status": "error",
                        "leaseProven": False,
                        "snapshotConsistencyProven": False,
                        "contentIdentityProven": False,
                        "message": str(exc),
                    },
                    ensure_ascii=True,
                    separators=(",", ":"),
                    sort_keys=True,
                )
            )
        else:
            print(f"MemPalace snapshot failed: {exc}", file=sys.stderr)
        sys.exit(1)

    if as_json:
        print(json.dumps(receipt, ensure_ascii=True, separators=(",", ":"), sort_keys=True))
        return
    identity = receipt.get("contentIdentity", {})
    print("MemPalace staged backup snapshot: complete")
    print(f"  Staged root:  {receipt['stagedRoot']}")
    print(f"  Receipt:      {receipt['receiptPath']}")
    print(f"  Files staged: {identity.get('fileCount')}")
    print(f"  Bytes staged: {identity.get('totalBytes'):,}")
    for label, entry in sorted((identity.get("counts") or {}).items()):
        print(f"  {label:<12} sqlite={entry.get('sqliteCount')} hnsw={entry.get('hnswCount')}")
    print(f"  Identity:     {receipt['contentIdentityDigest']}")
    print(f"  Duration:     {receipt['durationSeconds']}s")


def cmd_warm(args):
    """Pre-warm the vector search stack (embedding model + HNSW + any pending
    post-mutation work), so the next reader pays seconds, not minutes.

    Bulk mutations (dedup --apply, sqlite-replay) can leave the palace in a
    state where the FIRST subsequent open does heavy one-time work — measured
    at 1,004s after a 42,606-drawer dedup on 2026-07-06 (vs 4.6s once warm).
    Running `mempalace warm` right after any bulk mutation moves that cost to
    mutation time instead of ambushing the next bridge start or agent query.
    See iMelki/mempalace#19 and iMelki/agent-settings#209.
    """
    import json as _json
    import time as _time

    from ..searcher import search_memories

    palace_path = os.path.expanduser(args.palace) if args.palace else MempalaceConfig().palace_path
    as_json = getattr(args, "json", False)
    if not as_json:
        print(f"Warming palace at {palace_path} (model + HNSW + pending work)...")
    t0 = _time.time()
    out = search_memories("warmup", palace_path, n_results=1)
    elapsed = round(_time.time() - t0, 1)
    error = out.get("error") if isinstance(out, dict) else f"unexpected result type {type(out)}"
    payload = {
        "schema": "mempalace.warm.v1",
        "palace_path": palace_path,
        "warm_seconds": elapsed,
        "ok": error is None,
        "error": error,
    }
    if as_json:
        print(_json.dumps(payload))
    elif error:
        print(f"Warm FAILED after {elapsed}s: {error}")
    else:
        print(f"Palace warm in {elapsed}s.")
    if error:
        sys.exit(1)
