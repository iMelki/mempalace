"""Tests for the clean-client lease + staged consistent palace snapshot (#33)."""

from __future__ import annotations

import json
import base64
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import pytest

from mempalace import backup_snapshot
from mempalace.backup_snapshot import (
    SNAPSHOT_STATUS_AWAITING_VERIFICATION,
    PalaceSnapshotError,
    canonical_identity_digest,
    clean_client_lease,
    read_catalog,
    stage_palace_snapshot,
    verify_snapshot_receipt,
    verify_staged_snapshot,
)
from mempalace.palace import mine_palace_lock

SEGMENT_ID = "18f8562d-a1d7-4dfd-aa88-2b7fec9031bd"
CLOSET_SEGMENT_ID = "8beea981-29ec-4ac7-a678-8d8a7b981956"


def _build_palace(root: Path, *, embeddings: int = 3) -> Path:
    """Create a minimal Chroma-shaped palace: catalog + referenced segments."""

    root.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(root / "chroma.sqlite3")
    try:
        connection.execute("PRAGMA journal_mode=delete")
        connection.executescript(
            """
            CREATE TABLE collections (id TEXT PRIMARY KEY, name TEXT);
            CREATE TABLE segments (id TEXT PRIMARY KEY, collection TEXT, scope TEXT);
            CREATE TABLE embeddings (
                id INTEGER PRIMARY KEY, segment_id TEXT, embedding_id TEXT
            );
            """
        )
        for collection_id, name, vector_id, metadata_id in (
            ("col-drawers", "mempalace_drawers", SEGMENT_ID, "meta-drawers"),
            ("col-closets", "mempalace_closets", CLOSET_SEGMENT_ID, "meta-closets"),
        ):
            connection.execute("INSERT INTO collections VALUES (?, ?)", (collection_id, name))
            connection.execute(
                "INSERT INTO segments VALUES (?, ?, 'VECTOR')", (vector_id, collection_id)
            )
            connection.execute(
                "INSERT INTO segments VALUES (?, ?, 'METADATA')", (metadata_id, collection_id)
            )
            for index in range(embeddings):
                connection.execute(
                    "INSERT INTO embeddings (segment_id, embedding_id) VALUES (?, ?)",
                    (metadata_id, f"{name}-{index}"),
                )
        connection.commit()
    finally:
        connection.close()

    for segment_id in (SEGMENT_ID, CLOSET_SEGMENT_ID):
        segment = root / segment_id
        segment.mkdir()
        (segment / "header.bin").write_bytes(b"header" + segment_id.encode())
        (segment / "data_level0.bin").write_bytes(b"data" * 32)
        (segment / "link_lists.bin").write_bytes(b"links")

    (root / ".blob_seq_ids_migrated").write_text("", encoding="utf-8")
    metadata = root / ".mempalace"
    metadata.mkdir()
    (metadata / ".mempalace-directory-durable-v1").write_text("durable", encoding="utf-8")
    (metadata / "write-receipts").mkdir()
    (metadata / "write-receipts" / "receipt-1.json").write_text("{}", encoding="utf-8")
    (metadata / "repair-runs").mkdir()
    return root


@pytest.fixture()
def palace(tmp_path: Path) -> Path:
    return _build_palace(tmp_path / "palace")


@pytest.fixture(autouse=True)
def isolated_lock_dir(tmp_path_factory, monkeypatch):
    """Keep mine_palace_lock out of the developer's real ~/.mempalace/locks."""

    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


@pytest.fixture(autouse=True)
def isolated_maintenance_identity(monkeypatch):
    """Keep routine snapshot tests independent of native process/CIM probes."""
    monkeypatch.setattr(
        backup_snapshot,
        "maintenance_owner_identity",
        lambda: {
            "leaseSchemaVersion": 1,
            "ownerPid": os.getpid(),
            "ownerProcessStartedAtUtc": "2026-10-09T00:00:00.0000001Z",
            "bootId": "2026-10-08T00:00:00.0000000Z",
        },
    )


# --------------------------------------------------------------------------
# Clean-client lease
# --------------------------------------------------------------------------


def test_lease_raises_the_shared_maintenance_marker_and_lowers_it(palace, tmp_path):
    marker = tmp_path / "MemSys" / ".maintenance"
    with clean_client_lease(palace, maintenance_marker=marker) as lease:
        assert marker.exists()
        assert re.fullmatch(
            rb"mempalace backup-snapshot lease \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ pid=\d+\r\n",
            marker.read_bytes().splitlines(keepends=True)[0],
        )
        assert lease["palaceLockHeld"] is True
        assert lease["maintenanceMarkerRaisedByLease"] is True
    assert not marker.exists()


def test_marker_header_matches_the_historical_windows_recovery_consumer(palace, tmp_path):
    """Header compatibility only; augmented markers require PR1736 generic recovery."""

    supplied_root = os.environ.get("MEMSYS_AGENT_SETTINGS_ROOT")
    consumer = (
        Path(supplied_root) / "shared/tools/Invoke-MemSysMaintenanceMarkerRecovery.ps1"
        if supplied_root
        else Path(__file__).resolve().parents[4]
        / "agent-settings/shared/tools/Invoke-MemSysMaintenanceMarkerRecovery.ps1"
    )
    powershell = shutil.which("pwsh")
    if not consumer.is_file() or powershell is None:
        if supplied_root:
            pytest.fail("explicit canonical recovery consumer or pwsh is unavailable")
        pytest.skip("canonical MemSys recovery consumer and pwsh are not installed")

    script = """
    $tokens = $null; $errors = $null
    $ast = [Management.Automation.Language.Parser]::ParseFile($args[0], [ref]$tokens, [ref]$errors)
    if ($errors.Count -ne 0) { throw 'consumer parse failed' }
    $function = $ast.Find({ param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq 'Get-MemSysRecoveryExpectedText'
    }, $true)
    if ($null -eq $function) { throw 'consumer function missing' }
    . ([scriptblock]::Create($function.Extent.Text))
    $expected = Get-MemSysRecoveryExpectedText -LeaseStartedAtUtc (
        [datetimeoffset]::Parse($args[1])
    ) -OwnerProcessId ([int]$args[2])
    [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($expected))
    """
    marker = tmp_path / "MemSys" / ".maintenance"
    with clean_client_lease(palace, maintenance_marker=marker):
        payload = marker.read_bytes()
        match = re.fullmatch(
            rb"mempalace backup-snapshot lease (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) pid=(\d+)\r\n",
            payload.splitlines(keepends=True)[0],
        )
        assert match is not None
        result = subprocess.run(
            [
                powershell,
                "-NoProfile",
                "-NonInteractive",
                "-CommandWithArgs",
                script,
                str(consumer),
                match.group(1).decode("ascii"),
                match.group(2).decode("ascii"),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        expected = base64.b64decode(result.stdout.strip())
        assert payload.splitlines(keepends=True)[0] == expected
        assert payload.splitlines(keepends=True)[0].replace(b"\r\n", b"\n") != expected


def test_lease_blocks_and_preserves_a_pre_existing_maintenance_marker(palace, tmp_path):
    marker = tmp_path / "MemSys" / ".maintenance"
    marker.parent.mkdir(parents=True)
    marker.write_text("another operator", encoding="utf-8")
    with pytest.raises(PalaceSnapshotError, match="maintenance marker already exists"):
        with clean_client_lease(palace, maintenance_marker=marker):
            pytest.fail("a foreign pause cannot be borrowed for a snapshot")
    assert marker.read_text(encoding="utf-8") == "another operator"
    assert not list(marker.parent.glob(".maintenance.prepared-*"))


def test_lease_refuses_marker_created_at_exclusive_open(palace, tmp_path, monkeypatch):
    marker = tmp_path / "MemSys" / ".maintenance"
    real_link = os.link

    def inject_racer(source, target, *args, **kwargs):
        if target == marker:
            marker.write_text("late owner", encoding="utf-8")
        return real_link(source, target, *args, **kwargs)

    monkeypatch.setattr(backup_snapshot.os, "link", inject_racer)
    with pytest.raises(PalaceSnapshotError, match="maintenance marker already exists"):
        with clean_client_lease(palace, maintenance_marker=marker):
            pytest.fail("a late pause cannot be borrowed for a snapshot")
    assert marker.read_text(encoding="utf-8") == "late owner"
    assert not list(marker.parent.glob(".maintenance.prepared-*"))


@pytest.mark.skipif(os.name != "nt", reason="Windows CreateFile share mode proof")
def test_windows_pre_link_prepared_object_cannot_be_replaced_or_rewritten(
    palace, tmp_path, monkeypatch
):
    marker = tmp_path / "MemSys" / ".maintenance"
    real_link = os.link
    attempted = []

    def attempt_foreign_replacement(source, target, *args, **kwargs):
        try:
            source.rename(source.with_name("retired-prepared"))
        except OSError:
            attempted.append("rename-blocked")
        else:
            pytest.fail("prepared path was replaced before publication")
        try:
            with source.open("w", encoding="utf-8") as foreign:
                foreign.write("partial foreign bytes")
        except OSError:
            attempted.append("write-blocked")
        else:
            pytest.fail("prepared object was rewritten before publication")
        return real_link(source, target, *args, **kwargs)

    monkeypatch.setattr(backup_snapshot.os, "link", attempt_foreign_replacement)
    with clean_client_lease(palace, maintenance_marker=marker):
        assert attempted == ["rename-blocked", "write-blocked"]
        assert re.fullmatch(
            rb"mempalace backup-snapshot lease .* pid=\d+\r\n",
            marker.read_bytes().splitlines(keepends=True)[0],
        )
    assert not marker.exists()


@pytest.mark.parametrize("fault", ["write", "flush", "fstat-first", "fstat-second", "close"])
def test_lease_preparation_failure_never_publishes_partial_marker(
    palace, tmp_path, monkeypatch, fault
):
    marker = tmp_path / "MemSys" / ".maintenance"
    real_open = backup_snapshot._open_prepared_marker
    real_fstat = os.fstat
    fstat_calls = 0

    class FaultyStream:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            result = self.stream.__exit__(*args)
            if fault == "close":
                raise OSError("injected close failure")
            return result

        def fileno(self):
            return self.stream.fileno()

        def write(self, value):
            if fault == "write":
                self.stream.write("partial")
                raise OSError("injected write failure")
            return self.stream.write(value)

        def flush(self):
            if fault == "flush":
                raise OSError("injected flush failure")
            return self.stream.flush()

    def fault_open(path):
        return FaultyStream(real_open(path))

    def fault_fstat(fd):
        nonlocal fstat_calls
        fstat_calls += 1
        if fault == "fstat-first" and fstat_calls == 1:
            raise OSError("injected first fstat failure")
        if fault == "fstat-second" and fstat_calls == 2:
            raise OSError("injected second fstat failure")
        return real_fstat(fd)

    monkeypatch.setattr(backup_snapshot, "_open_prepared_marker", fault_open)
    monkeypatch.setattr(backup_snapshot.os, "fstat", fault_fstat)
    with pytest.raises(PalaceSnapshotError, match="maintenance marker cannot be raised"):
        with clean_client_lease(palace, maintenance_marker=marker):
            pytest.fail("failed preparation cannot grant a lease")
    assert not marker.exists()


def test_lease_preserves_foreign_prepared_file_and_removes_own_marker(
    palace, tmp_path, monkeypatch
):
    marker = tmp_path / "MemSys" / ".maintenance"
    real_unlink_owned = backup_snapshot._retain_owned_marker
    replaced = False

    def inject_replacement(path, identity, **kwargs):
        nonlocal replaced
        if path != marker and not replaced:
            replaced = True
            retired = path.with_name("retired-prepared")
            path.rename(retired)
            path.write_text("foreign prepared file", encoding="utf-8")
        return real_unlink_owned(path, identity, **kwargs)

    monkeypatch.setattr(backup_snapshot, "_retain_owned_marker", inject_replacement)
    with pytest.raises(PalaceSnapshotError, match="ownership changed"):
        with clean_client_lease(palace, maintenance_marker=marker):
            pytest.fail("a foreign prepared file must not be removed")
    assert not marker.exists()
    assert (
        next(marker.parent.glob(".maintenance.prepared-*")).read_text() == "foreign prepared file"
    )


@pytest.mark.parametrize("release_denied", [False, True])
def test_lease_recovers_or_preserves_complete_marker_after_post_link_error(
    palace, tmp_path, monkeypatch, release_denied
):
    marker = tmp_path / "MemSys" / ".maintenance"
    real_link = os.link
    real_release = backup_snapshot.rename_owned_marker

    def link_then_fail(source, target, *args, **kwargs):
        real_link(source, target, *args, **kwargs)
        raise OSError("injected post-link failure")

    def deny_marker_release(path, *args, **kwargs):
        if release_denied and path == marker:
            raise OSError("injected release failure")
        return real_release(path, *args, **kwargs)

    monkeypatch.setattr(backup_snapshot.os, "link", link_then_fail)
    monkeypatch.setattr(backup_snapshot, "rename_owned_marker", deny_marker_release)
    message = "maintenance marker release failed" if release_denied else "marker cannot be raised"
    with pytest.raises(PalaceSnapshotError, match=message) as caught:
        with clean_client_lease(palace, maintenance_marker=marker):
            pytest.fail("a failed publication cannot grant the lease")
    if release_denied:
        assert isinstance(caught.value.__cause__, OSError)
        assert str(caught.value.__cause__) == "injected release failure"
        assert b"ownerProcessStartedAtUtc=" in marker.read_bytes()
        assert b"bootId=" in marker.read_bytes()
        assert re.fullmatch(
            rb"mempalace backup-snapshot lease .* pid=\d+\r\n",
            marker.read_bytes().splitlines(keepends=True)[0],
        )
    else:
        assert not marker.exists()


def test_lease_preserves_replacement_marker_during_release(palace, tmp_path):
    marker = tmp_path / "MemSys" / ".maintenance"
    retired = tmp_path / "MemSys" / "retired-owned-marker"
    with pytest.raises(PalaceSnapshotError, match="ownership changed"):
        with clean_client_lease(palace, maintenance_marker=marker):
            marker.rename(retired)
            marker.write_text("replacement owner", encoding="utf-8")
    assert retired.read_text(encoding="utf-8").startswith("mempalace backup-snapshot lease ")
    assert marker.read_text(encoding="utf-8") == "replacement owner"


def test_lease_fails_closed_when_a_writer_already_holds_the_palace_lock(palace, tmp_path):
    with mine_palace_lock(str(palace.resolve())):
        with pytest.raises(PalaceSnapshotError, match="clean-client lease unavailable"):
            with clean_client_lease(palace, use_maintenance_marker=False):
                pytest.fail("lease must not be granted while a writer holds the lock")


def test_snapshot_fails_closed_when_a_writer_holds_the_lock(palace, tmp_path):
    with mine_palace_lock(str(palace.resolve())):
        with pytest.raises(PalaceSnapshotError, match="clean-client lease unavailable"):
            stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    assert not (tmp_path / "staging" / "palace").exists()


# --------------------------------------------------------------------------
# Staged consistent snapshot
# --------------------------------------------------------------------------


def test_snapshot_stages_catalog_segments_and_metadata(palace, tmp_path):
    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    staged = Path(receipt["stagedRoot"])

    assert receipt["status"] == "complete"
    assert receipt["snapshotConsistencyProven"] is True
    assert receipt["contentIdentityProven"] is True
    assert receipt["leaseProven"] is True
    assert receipt["sqliteSnapshot"]["integrityCheck"] == "deferred-weekly"
    assert receipt["sqliteSnapshot"]["quickCheck"] == "ok"
    assert receipt["sqliteSnapshot"]["method"] == "sqlite-online-backup"

    assert (staged / "chroma.sqlite3").is_file()
    assert (staged / SEGMENT_ID / "header.bin").is_file()
    assert (staged / CLOSET_SEGMENT_ID / "data_level0.bin").is_file()
    assert (staged / ".blob_seq_ids_migrated").is_file()
    assert (staged / ".mempalace" / "write-receipts" / "receipt-1.json").is_file()

    # The staged catalog is byte-identical in content to the source catalog.
    assert read_catalog(staged / "chroma.sqlite3") == read_catalog(palace / "chroma.sqlite3")


def test_snapshot_excludes_stale_sidecars_quarantine_and_unreferenced_segments(palace, tmp_path):
    (palace / "chroma.sqlite3.bak_20260705").write_bytes(b"stale" * 1000)
    (palace / "palace.db").write_text("", encoding="utf-8")
    unreferenced = palace / "d7028039-f033-428f-acac-7a03532d1543"
    unreferenced.mkdir()
    (unreferenced / "header.bin").write_bytes(b"orphan")
    quarantine = palace / "38461f25-7e34-4eed-82bb-35a27b14479d.orphan-quarantine-20260702T061956"
    quarantine.mkdir()
    (quarantine / "header.bin").write_bytes(b"quarantined")

    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    staged_names = {
        entry["relativePath"].split("/", 1)[0] for entry in receipt["contentIdentity"]["files"]
    }
    assert "chroma.sqlite3.bak_20260705" not in staged_names
    assert "palace.db" not in staged_names
    assert unreferenced.name not in staged_names
    assert quarantine.name not in staged_names


def test_snapshot_refuses_a_live_sqlite_sidecar(palace, tmp_path):
    (palace / "chroma.sqlite3-wal").write_bytes(b"pending")
    with pytest.raises(PalaceSnapshotError, match="live SQLite sidecars present"):
        stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)


def test_snapshot_refuses_unclassified_palace_metadata(palace, tmp_path):
    (palace / ".mempalace" / "surprise").mkdir()
    with pytest.raises(PalaceSnapshotError, match="unclassified .mempalace metadata"):
        stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)


def test_snapshot_refuses_staging_inside_the_palace(palace):
    with pytest.raises(PalaceSnapshotError, match="must not live inside the palace root"):
        stage_palace_snapshot(palace, palace / "staging", use_maintenance_marker=False)


def test_snapshot_refuses_staging_that_contains_the_palace(palace):
    with pytest.raises(PalaceSnapshotError, match="palace root"):
        stage_palace_snapshot(palace, palace.parent, use_maintenance_marker=False)


_LEGACY_RECEIPT_SCHEMA = "mempalace-backup-snapshot-receipt/v1"


def _legacy_v1_verifier_accepts(receipt: dict) -> bool:
    """The pre-weekly verifier: schema v1, complete, three proof flags. It ignores integrityCheck."""
    if receipt.get("schema") != _LEGACY_RECEIPT_SCHEMA:
        return False
    if receipt.get("status") != "complete":
        return False
    return all(
        receipt.get(flag)
        for flag in ("leaseProven", "snapshotConsistencyProven", "contentIdentityProven")
    )


def test_deferred_weekly_receipt_is_rejected_by_a_v1_verifier(palace, tmp_path):
    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    assert receipt["status"] == "complete"
    assert receipt["sqliteSnapshot"]["integrityCheck"] == "deferred-weekly"
    assert receipt["leaseProven"] is True
    assert receipt["snapshotConsistencyProven"] is True
    assert receipt["contentIdentityProven"] is True
    assert _legacy_v1_verifier_accepts(receipt) is False


def test_new_verifier_accepts_deferred_weekly_and_reports_missing_weekly(palace, tmp_path):
    from mempalace.snapshot_verification import receipt_verification_exit_code

    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    result = verify_snapshot_receipt(receipt["receiptPath"])
    assert result["valid"] is True
    assert result["weeklyVerification"]["status"] == "missing"
    assert receipt_verification_exit_code(result) == 3


def test_historical_v1_deferred_weekly_receipt_stays_verifiable(palace, tmp_path):
    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    payload = json.loads(Path(receipt["receiptPath"]).read_text(encoding="utf-8"))
    payload["schema"] = _LEGACY_RECEIPT_SCHEMA
    historical = tmp_path / "historical-v1.json"
    historical.write_text(json.dumps(payload), encoding="utf-8")
    result = verify_snapshot_receipt(historical, staged_root=receipt["stagedRoot"])
    assert result["valid"] is True


@pytest.mark.parametrize("schema", ([], {}))
def test_verify_treats_a_non_string_schema_as_unexpected(tmp_path, schema):
    live = tmp_path / "live"
    staged = tmp_path / "staged"
    live.mkdir()
    staged.mkdir()
    receipt_path = tmp_path / "out" / "backup-snapshot-receipt.json"
    receipt_path.parent.mkdir()
    payload = {
        "schema": schema,
        "status": "complete",
        "leaseProven": True,
        "snapshotConsistencyProven": True,
        "contentIdentityProven": True,
        "palaceRoot": str(live.resolve()),
        "stagedRoot": str(staged.resolve()),
        "contentIdentity": {"files": [], "counts": {}},
        "contentIdentityDigest": "sha256:not-checked-here",
    }
    receipt_path.write_text(json.dumps(payload), encoding="utf-8")
    result = verify_snapshot_receipt(receipt_path, verify_hashes=False)
    assert any(problem.startswith("unexpected-schema:") for problem in result["problems"])


@pytest.mark.parametrize("schema", ([], {}))
def test_read_generation_rejects_a_non_string_schema(tmp_path, schema):
    from mempalace.snapshot_verification import read_generation

    generation = tmp_path / "gen"
    generation.mkdir()
    receipt = {
        "schema": schema,
        "status": "complete",
        "generatedAt": "2026-12-16T00:00:00+00:00",
        "palaceRoot": str(tmp_path / "live"),
        "stagedRoot": str(generation / "palace"),
    }
    path = generation / "backup-snapshot-receipt.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(PalaceSnapshotError, match="unexpected snapshot receipt schema"):
        read_generation(path, tmp_path)


def test_weekly_selection_accepts_a_v2_deferred_weekly_receipt(tmp_path):
    from mempalace.backup_snapshot import SNAPSHOT_RECEIPT_FILENAME
    from mempalace.snapshot_verification import latest_snapshot

    live = tmp_path / "live"
    live.mkdir()
    generation = tmp_path / "backup" / "2026-12-16"
    generation.mkdir(parents=True)
    receipt = {
        "schema": "mempalace-backup-snapshot-receipt/v2",
        "status": "complete",
        "generatedAt": "2026-12-16T00:00:00+00:00",
        "palaceRoot": str(live),
        "stagedRoot": str(generation / "palace"),
        "sqliteSnapshot": {"integrityCheck": "deferred-weekly"},
        "leaseProven": True,
        "snapshotConsistencyProven": True,
        "contentIdentityProven": True,
    }
    (generation / SNAPSHOT_RECEIPT_FILENAME).write_text(json.dumps(receipt), encoding="utf-8")
    _selected_path, selected = latest_snapshot(tmp_path / "backup")
    assert selected["schema"] == "mempalace-backup-snapshot-receipt/v2"
    assert selected["sqliteSnapshot"]["integrityCheck"] == "deferred-weekly"


def test_outside_live_rejects_a_backup_that_contains_the_palace(tmp_path):
    from mempalace.snapshot_verification import outside_live

    live = tmp_path / "palace"
    live.mkdir()
    with pytest.raises(PalaceSnapshotError, match="live palace"):
        outside_live(tmp_path.resolve(), live.resolve())


def test_verify_staged_snapshot_rejects_staging_that_contains_the_palace(tmp_path):
    from mempalace.backup_snapshot import (
        SNAPSHOT_RECEIPT_FILENAME,
        STAGING_MANIFEST_FILENAME,
        STAGING_MANIFEST_SCHEMA,
    )

    staging = tmp_path / "staging"
    live = staging / "live-palace"
    live.mkdir(parents=True)
    (staging / STAGING_MANIFEST_FILENAME).write_text(
        json.dumps({"schema": STAGING_MANIFEST_SCHEMA, "palaceRoot": str(live)}),
        encoding="utf-8",
    )
    (staging / SNAPSHOT_RECEIPT_FILENAME).write_text("{}", encoding="utf-8")
    with pytest.raises(PalaceSnapshotError, match="live palace"):
        verify_staged_snapshot(staging)


def test_verify_rejects_a_staged_root_that_contains_the_live_palace(tmp_path):
    live = tmp_path / "live"
    live.mkdir()
    receipt_path = tmp_path / "backup-snapshot-receipt.json"
    payload = {
        "schema": _LEGACY_RECEIPT_SCHEMA,
        "status": "complete",
        "leaseProven": True,
        "snapshotConsistencyProven": True,
        "contentIdentityProven": True,
        "palaceRoot": str(live.resolve()),
        "stagedRoot": str(tmp_path.resolve()),
        "contentIdentity": {"files": [], "counts": {}},
        "contentIdentityDigest": "sha256:not-the-point-of-this-test",
    }
    receipt_path.write_text(json.dumps(payload), encoding="utf-8")
    result = verify_snapshot_receipt(receipt_path, verify_hashes=False)
    assert any("live palace" in problem for problem in result["problems"])


def test_weekly_status_rejects_a_null_content_identity(tmp_path):
    import hashlib
    from datetime import datetime, timezone

    from mempalace.snapshot_verification import WEEKLY_FILENAME, WEEKLY_SCHEMA, weekly_status

    receipt = tmp_path / "gen" / "backup-snapshot-receipt.json"
    receipt.parent.mkdir()
    receipt.write_bytes(b"{}\n")
    expected = "sha256:" + hashlib.sha256(receipt.read_bytes()).hexdigest()
    finished = datetime.now(timezone.utc).isoformat()
    weekly = {
        "schema": WEEKLY_SCHEMA,
        "status": "complete",
        "integrityCheck": "ok",
        "snapshotReceiptSha256": expected,
        "databaseSha256": "sha256:" + ("a" * 64),
        "finishedAt": finished,
        "generatedAt": finished,
    }
    (receipt.parent / WEEKLY_FILENAME).write_text(json.dumps(weekly), encoding="utf-8")
    status = weekly_status(receipt, {"contentIdentity": None})
    assert status["status"] == "invalid"


def test_snapshot_refuses_a_non_empty_staging_directory(palace, tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "leftover.txt").write_text("x", encoding="utf-8")
    with pytest.raises(PalaceSnapshotError, match="staging directory is not empty"):
        stage_palace_snapshot(palace, staging, use_maintenance_marker=False)


def test_snapshot_fails_closed_when_another_connection_commits_mid_window(
    palace, tmp_path, monkeypatch
):
    """A data_version change is direct evidence the clean-client lease leaked."""

    real_snapshot = backup_snapshot._snapshot_sqlite

    def _writing_snapshot(source, destination, *, progress=False):
        result = real_snapshot(source, destination, progress=progress)
        intruder = sqlite3.connect(str(source))
        try:
            intruder.execute(
                "INSERT INTO embeddings (segment_id, embedding_id) VALUES ('meta-drawers', 'x')"
            )
            intruder.commit()
        finally:
            intruder.close()
        return result

    monkeypatch.setattr(backup_snapshot, "_snapshot_sqlite", _writing_snapshot)
    with pytest.raises(PalaceSnapshotError, match="clean-client lease was violated"):
        stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)


def test_snapshot_reports_the_source_journal_mode_and_page_geometry(palace, tmp_path):
    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    lease = receipt["lease"]
    assert lease["sourceJournalMode"] == "delete"
    assert lease["sourcePageCount"] > 0
    assert lease["initialDataVersion"] == lease["finalDataVersion"]
    assert lease["writerQuiescenceProven"] is True


# --------------------------------------------------------------------------
# Content-identity proof
# --------------------------------------------------------------------------


def test_receipt_hashes_every_staged_file(palace, tmp_path):
    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    staged = Path(receipt["stagedRoot"])
    on_disk = {p.relative_to(staged).as_posix() for p in staged.rglob("*") if p.is_file()}
    hashed = {entry["relativePath"] for entry in receipt["contentIdentity"]["files"]}
    assert hashed == on_disk
    assert all(
        entry["sha256"].startswith("sha256:") for entry in receipt["contentIdentity"]["files"]
    )


def test_receipt_is_written_to_disk_and_is_not_overwritten(palace, tmp_path):
    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    written = json.loads(Path(receipt["receiptPath"]).read_text(encoding="utf-8"))
    assert written["contentIdentityDigest"] == receipt["contentIdentityDigest"]
    with pytest.raises(PalaceSnapshotError, match="staging directory is not empty"):
        stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)


def test_verification_accepts_an_untouched_snapshot(palace, tmp_path):
    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    result = verify_snapshot_receipt(receipt["receiptPath"])
    assert result["valid"] is True
    assert result["problems"] == []
    assert result["hashesVerified"] == receipt["contentIdentity"]["fileCount"]


def test_verification_detects_a_tampered_staged_file(palace, tmp_path):
    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    target = Path(receipt["stagedRoot"]) / SEGMENT_ID / "data_level0.bin"
    target.write_bytes(b"tamp" * 32)  # same length, different content
    result = verify_snapshot_receipt(receipt["receiptPath"])
    assert result["valid"] is False
    assert any(problem.startswith("staged-file-hash-mismatch") for problem in result["problems"])


def test_verification_detects_a_missing_staged_file(palace, tmp_path):
    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    (Path(receipt["stagedRoot"]) / SEGMENT_ID / "link_lists.bin").unlink()
    result = verify_snapshot_receipt(receipt["receiptPath"])
    assert result["valid"] is False
    assert any(problem.startswith("staged-file-missing") for problem in result["problems"])


def test_structural_verification_skips_hashing_but_still_binds_the_digest(palace, tmp_path):
    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    result = verify_snapshot_receipt(receipt["receiptPath"], verify_hashes=False)
    assert result["valid"] is True
    assert result["hashesVerified"] == 0

    receipt_path = Path(receipt["receiptPath"])
    tampered = json.loads(receipt_path.read_text(encoding="utf-8"))
    tampered["contentIdentity"]["files"][0]["sha256"] = "sha256:" + "0" * 64
    receipt_path.write_text(json.dumps(tampered), encoding="utf-8")
    retried = verify_snapshot_receipt(receipt_path, verify_hashes=False)
    assert retried["valid"] is False
    assert "content-identity-digest-mismatch" in retried["problems"]


def test_verification_rejects_a_receipt_with_unset_proof_flags(palace, tmp_path):
    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    receipt_path = Path(receipt["receiptPath"])
    payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    payload["snapshotConsistencyProven"] = False
    receipt_path.write_text(json.dumps(payload), encoding="utf-8")
    result = verify_snapshot_receipt(receipt_path, verify_hashes=False)
    assert result["valid"] is False
    assert "proof-flag-not-set:snapshotConsistencyProven" in result["problems"]


def test_identity_digest_is_canonical_and_order_independent():
    left = canonical_identity_digest({"b": 2, "a": [1, {"y": 1, "x": 0}]})
    right = canonical_identity_digest({"a": [1, {"x": 0, "y": 1}], "b": 2})
    assert left == right


# --------------------------------------------------------------------------
# Deferred verification (memsys#423 follow-up): copy now, verify later in a
# separately scheduled, separately timed lane.
# --------------------------------------------------------------------------


def test_defer_verification_copies_without_running_integrity_check_or_hashing(
    palace, tmp_path, monkeypatch
):
    integrity_calls = []
    hash_calls = []
    monkeypatch.setattr(
        backup_snapshot,
        "_sqlite_quick_check",
        lambda *a, **k: integrity_calls.append(1) or "ok",
    )
    monkeypatch.setattr(
        backup_snapshot,
        "_hash_staged_tree",
        lambda *a, **k: hash_calls.append(1) or ([], 0),
    )

    receipt = stage_palace_snapshot(
        palace, tmp_path / "staging", use_maintenance_marker=False, verify=False
    )

    assert integrity_calls == []
    assert hash_calls == []
    assert receipt["status"] == SNAPSHOT_STATUS_AWAITING_VERIFICATION
    assert receipt["leaseProven"] is True
    assert receipt["snapshotConsistencyProven"] is False
    assert receipt["contentIdentityProven"] is False
    assert receipt["sqliteSnapshot"]["integrityCheck"] == "deferred"
    assert receipt["contentIdentity"] is None
    assert receipt["verification"]["status"] == "pending"

    # The copy itself still happened: the staged tree is real and complete.
    staged = Path(receipt["stagedRoot"])
    assert (staged / "chroma.sqlite3").is_file()
    assert (staged / SEGMENT_ID / "header.bin").is_file()

    manifest_path = Path(receipt["manifestPath"])
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema"] == "mempalace-backup-snapshot-staging-manifest/v1"
    assert isinstance(manifest["sourceCounts"], dict)

    on_disk_receipt = json.loads(Path(receipt["receiptPath"]).read_text(encoding="utf-8"))
    assert on_disk_receipt["status"] == SNAPSHOT_STATUS_AWAITING_VERIFICATION


def test_verify_staged_snapshot_proves_a_previously_unverified_generation(palace, tmp_path):
    staging = tmp_path / "staging"
    copy_receipt = stage_palace_snapshot(
        palace, staging, use_maintenance_marker=False, verify=False
    )
    assert copy_receipt["status"] == SNAPSHOT_STATUS_AWAITING_VERIFICATION

    final_receipt = verify_staged_snapshot(staging)

    assert final_receipt["status"] == "complete"
    assert final_receipt["leaseProven"] is True
    assert final_receipt["snapshotConsistencyProven"] is True
    assert final_receipt["contentIdentityProven"] is True
    assert final_receipt["sqliteSnapshot"]["integrityCheck"] == "deferred-weekly"
    assert final_receipt["sqliteSnapshot"]["quickCheck"] == "ok"
    assert final_receipt["contentIdentity"]["fileCount"] > 0
    assert final_receipt["verification"]["status"] == "complete"

    # The staged tree is fully and correctly hashed, matching an immediate
    # (verify=True) run over an equivalent palace.
    staged = Path(final_receipt["stagedRoot"])
    on_disk = {p.relative_to(staged).as_posix() for p in staged.rglob("*") if p.is_file()}
    hashed = {entry["relativePath"] for entry in final_receipt["contentIdentity"]["files"]}
    assert hashed == on_disk

    # The SAME on-disk receipt file was rewritten in place -- not a second file.
    rewritten = json.loads(Path(final_receipt["receiptPath"]).read_text(encoding="utf-8"))
    assert rewritten["status"] == "complete"
    assert rewritten["contentIdentityDigest"] == final_receipt["contentIdentityDigest"]

    # verify_snapshot_receipt's cheap structural re-check accepts the result.
    structural = verify_snapshot_receipt(final_receipt["receiptPath"], verify_hashes=False)
    assert structural["valid"] is True


def test_verify_staged_snapshot_reports_a_failed_integrity_check_without_silently_accepting(
    palace, tmp_path, monkeypatch
):
    staging = tmp_path / "staging"
    stage_palace_snapshot(palace, staging, use_maintenance_marker=False, verify=False)

    monkeypatch.setattr(
        backup_snapshot,
        "_sqlite_quick_check",
        lambda *a, **k: (_ for _ in ()).throw(
            PalaceSnapshotError("snapshot SQLite quick check did not return ok: corrupt")
        ),
    )

    final_receipt = verify_staged_snapshot(staging)

    # Failure is REPORTED, not silently accepted as proven.
    assert final_receipt["status"] == "error"
    assert final_receipt["snapshotConsistencyProven"] is False
    assert final_receipt["contentIdentityProven"] is False
    assert final_receipt["verification"]["status"] == "failed"
    assert "corrupt" in final_receipt["verification"]["message"]

    # The on-disk receipt reflects the failure -- the generation is never left
    # claiming (or looking like) a proven backup.
    on_disk = json.loads(Path(final_receipt["receiptPath"]).read_text(encoding="utf-8"))
    assert on_disk["status"] == "error"
    assert on_disk["snapshotConsistencyProven"] is False


def test_verify_staged_snapshot_reports_a_content_identity_mismatch(palace, tmp_path):
    staging = tmp_path / "staging"
    copy_receipt = stage_palace_snapshot(
        palace, staging, use_maintenance_marker=False, verify=False
    )
    manifest_path = Path(copy_receipt["manifestPath"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    # Force a mismatch against whatever the staged copy's own counts compute
    # to (this fixture's minimal palace naturally produces {} for both sides).
    manifest["sourceCounts"] = {
        "drawers": {"segmentId": "fixture", "sqliteCount": 999999, "hnswCount": 999999}
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    final_receipt = verify_staged_snapshot(staging)

    assert final_receipt["status"] == "error"
    assert final_receipt["contentIdentityProven"] is False
    assert "content identity failed" in final_receipt["verification"]["message"]


def test_verify_staged_snapshot_requires_a_staging_manifest(tmp_path):
    staging = tmp_path / "staging"
    (staging / "palace").mkdir(parents=True)
    with pytest.raises(PalaceSnapshotError, match="staging manifest is missing"):
        verify_staged_snapshot(staging)


def test_stage_palace_snapshot_defaults_to_verify_true(palace, tmp_path):
    """Backward compatibility: every existing caller omits verify=..., and must
    keep getting the original, fully-proven-inline behavior."""

    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    assert receipt["status"] == "complete"
    assert receipt["snapshotConsistencyProven"] is True
    assert receipt["contentIdentityProven"] is True


def test_snapshot_never_mutates_the_source_palace(palace, tmp_path):
    before = {
        path.relative_to(palace).as_posix(): path.stat().st_size
        for path in sorted(palace.rglob("*"))
        if path.is_file()
    }
    stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    after = {
        path.relative_to(palace).as_posix(): path.stat().st_size
        for path in sorted(palace.rglob("*"))
        if path.is_file()
    }
    assert before == after


# --------------------------------------------------------------------------
# Overlapped file copies
# --------------------------------------------------------------------------


def _add_many_files(root: Path, count: int) -> None:
    segment = root / SEGMENT_ID
    nested = segment / "nested"
    nested.mkdir()
    for index in range(count):
        (segment / f"file-{index:03}.bin").write_bytes(bytes([index % 251]) * (index + 1))
        (nested / f"n-{index:03}.bin").write_bytes(b"n" * (index + 2))


def _staged_files(receipt: dict) -> dict[str, str]:
    return {entry["relativePath"]: entry["sha256"] for entry in receipt["contentIdentity"]["files"]}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, backup_snapshot.DEFAULT_COPY_WORKERS),
        ("", backup_snapshot.DEFAULT_COPY_WORKERS),
        ("not-a-number", backup_snapshot.DEFAULT_COPY_WORKERS),
        ("1", 1),
        ("0", 1),
        ("-3", 1),
        ("4", 4),
        ("999", backup_snapshot.MAX_COPY_WORKERS),
    ],
)
def test_copy_workers_setting_is_clamped_and_defaults_safely(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv(backup_snapshot.COPY_WORKERS_ENV, raising=False)
    else:
        monkeypatch.setenv(backup_snapshot.COPY_WORKERS_ENV, raw)
    assert backup_snapshot._copy_workers() == expected


def test_overlapped_and_serial_copies_stage_identical_trees(palace, tmp_path, monkeypatch):
    _add_many_files(palace, 60)

    monkeypatch.setenv(backup_snapshot.COPY_WORKERS_ENV, "1")
    serial = stage_palace_snapshot(palace, tmp_path / "serial", use_maintenance_marker=False)
    monkeypatch.setenv(backup_snapshot.COPY_WORKERS_ENV, "8")
    pooled = stage_palace_snapshot(palace, tmp_path / "pooled", use_maintenance_marker=False)

    assert pooled["stagedEntries"] == serial["stagedEntries"]
    assert _staged_files(pooled) == _staged_files(serial)
    segment_entry = next(e for e in pooled["stagedEntries"] if e["relativePath"] == SEGMENT_ID)
    assert segment_entry["fileCount"] == 3 + 2 * 60
    assert segment_entry["bytes"] > 0
    # Every entry's counts match what actually landed in the staged tree.
    staged_root = Path(pooled["stagedRoot"])
    for entry in pooled["stagedEntries"]:
        staged = staged_root / entry["relativePath"]
        files = [p for p in staged.rglob("*") if p.is_file()] if staged.is_dir() else [staged]
        assert entry["fileCount"] == len(files), entry["relativePath"]
        assert entry["bytes"] == sum(p.stat().st_size for p in files), entry["relativePath"]


def test_file_copies_really_overlap_when_workers_are_configured(palace, tmp_path, monkeypatch):
    _add_many_files(palace, 10)
    monkeypatch.setenv(backup_snapshot.COPY_WORKERS_ENV, "4")
    barrier = threading.Barrier(4, timeout=10)
    lock = threading.Lock()
    waiting = [0]
    real_copy2 = shutil.copy2

    def copy2_after_meeting(source, destination, **kwargs):
        with lock:
            waiting[0] += 1
            joins = waiting[0] <= 4
        if joins:
            # Only passes when four copies are in flight at the same time.
            barrier.wait()
        return real_copy2(source, destination, **kwargs)

    monkeypatch.setattr(backup_snapshot.shutil, "copy2", copy2_after_meeting)
    receipt = stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    assert receipt["status"] == "complete"


def test_a_failing_file_copy_aborts_the_snapshot_and_releases_the_lock(
    palace, tmp_path, monkeypatch
):
    _add_many_files(palace, 20)
    monkeypatch.setenv(backup_snapshot.COPY_WORKERS_ENV, "4")
    real_copy2 = shutil.copy2

    def copy2_failing_once(source, destination, **kwargs):
        if Path(source).name == "n-007.bin":
            raise OSError("simulated read failure")
        return real_copy2(source, destination, **kwargs)

    monkeypatch.setattr(backup_snapshot.shutil, "copy2", copy2_failing_once)
    with pytest.raises(OSError, match="simulated read failure"):
        stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)

    # The lease was released: a writer can take the palace lock again.
    with mine_palace_lock(str(palace.resolve())):
        pass


def test_the_first_copy_failure_cancels_the_copies_not_yet_started(tmp_path, monkeypatch):
    pairs = []
    for index in range(40):
        source = tmp_path / f"src-{index:02d}.bin"
        source.write_bytes(b"x")
        pairs.append((source, tmp_path / f"dst-{index:02d}.bin"))
    started: list[str] = []
    lock = threading.Lock()

    def copy2_failing_first(source, destination, **kwargs):
        with lock:
            started.append(Path(source).name)
        if Path(source).name == "src-00.bin":
            raise OSError("simulated read failure")
        time.sleep(0.05)
        return shutil.copyfile(source, destination)

    monkeypatch.setattr(backup_snapshot.shutil, "copy2", copy2_failing_first)
    with pytest.raises(OSError, match="simulated read failure"):
        backup_snapshot._copy_planned_files(pairs, workers=2)

    # Without cancelling, two workers would go on to copy all 40 files.
    assert len(started) < len(pairs) // 2


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_a_link_inside_a_segment_is_refused_before_any_file_is_copied(
    palace, tmp_path, monkeypatch
):
    target = tmp_path / "outside.bin"
    target.write_bytes(b"outside")
    try:
        (palace / SEGMENT_ID / "linked.bin").symlink_to(target)
    except OSError:
        pytest.skip("cannot create symlinks here")
    copied: list[Path] = []
    real_copy2 = shutil.copy2

    def counting_copy2(source, destination, **kwargs):
        copied.append(Path(source))
        return real_copy2(source, destination, **kwargs)

    monkeypatch.setattr(backup_snapshot.shutil, "copy2", counting_copy2)
    with pytest.raises(PalaceSnapshotError, match="refusing to copy a reparse point"):
        stage_palace_snapshot(palace, tmp_path / "staging", use_maintenance_marker=False)
    assert copied == []
