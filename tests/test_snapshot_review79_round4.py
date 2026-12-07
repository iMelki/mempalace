"""Non-string weekly timestamps stay invalid instead of raising."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from mempalace import backup_snapshot as backup
from mempalace import snapshot_verification as verification
from test_backup_snapshot import _build_palace
from test_snapshot_quick_weekly import damaged_page, stage


def write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


def verified_weekly(tmp_path):
    live, staging, _ = stage(tmp_path)
    backup.verify_weekly_snapshot(staging.parent, palace_path=live, budget_seconds=30)
    return staging


def readback(staging):
    return backup.verify_snapshot_receipt(staging / backup.SNAPSHOT_RECEIPT_FILENAME)


@pytest.mark.parametrize("field", ["finishedAt", "generatedAt"])
@pytest.mark.parametrize("value", [None, 1710000000])
def test_weekly_sidecar_rejects_non_string_timestamp(tmp_path, field, value):
    staging = verified_weekly(tmp_path)
    sidecar = staging / verification.WEEKLY_FILENAME
    weekly = json.loads(sidecar.read_text(encoding="utf-8"))
    weekly[field] = value
    write_json(sidecar, weekly)
    result = readback(staging)
    problem = result["weeklyVerification"]["problem"]
    assert result["weeklyVerification"]["status"] == "invalid"
    assert f"{field} must be a non-empty string" in problem


@pytest.mark.parametrize("value", [None, 1710000000])
def test_weekly_failure_rejects_non_string_generated_at(tmp_path, value):
    staging = verified_weekly(tmp_path)
    receipt = staging / backup.SNAPSHOT_RECEIPT_FILENAME
    expected = "sha256:" + hashlib.sha256(receipt.read_bytes()).hexdigest()
    write_json(
        staging / verification.WEEKLY_INVALIDATION_FILENAME,
        {
            "schema": verification.WEEKLY_SCHEMA,
            "status": "error",
            "snapshotReceiptSha256": expected,
            "generatedAt": value,
            "message": "receipt write failed",
        },
    )
    result = readback(staging)
    weekly = result["weeklyVerification"]
    assert weekly["status"] == "invalid"
    assert "generatedAt must be a non-empty string" in weekly["problem"]


def test_weekly_rerun_replaces_null_finished_at(tmp_path):
    live, staging, _ = stage(tmp_path)
    backup.verify_weekly_snapshot(staging.parent, palace_path=live, budget_seconds=30)
    sidecar = staging / verification.WEEKLY_FILENAME
    weekly = json.loads(sidecar.read_text(encoding="utf-8"))
    weekly["finishedAt"] = None
    write_json(sidecar, weekly)
    result = backup.verify_weekly_snapshot(staging.parent, palace_path=live, budget_seconds=30)
    assert result["status"] == "complete"
    assert isinstance(result["finishedAt"], str) and result["finishedAt"]
    assert readback(staging)["weeklyVerification"]["status"] == "complete"


def test_cli_null_finished_at_exits_without_traceback(tmp_path):
    staging = verified_weekly(tmp_path)
    sidecar = staging / verification.WEEKLY_FILENAME
    weekly = json.loads(sidecar.read_text(encoding="utf-8"))
    weekly["finishedAt"] = None
    write_json(sidecar, weekly)
    command = [
        sys.executable,
        "-B",
        "-m",
        "mempalace.backup_snapshot",
        "--verify-receipt",
        str(staging / backup.SNAPSHOT_RECEIPT_FILENAME),
        "--json",
    ]
    completed = subprocess.run(
        command,
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    assert completed.returncode == 2, completed.stdout + completed.stderr
    assert "Traceback" not in completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["weeklyVerification"]["status"] == "invalid"


@pytest.mark.parametrize("field", ["finishedAt", "generatedAt"])
def test_weekly_sidecar_rejects_naive_timestamp(tmp_path, field):
    staging = verified_weekly(tmp_path)
    sidecar = staging / verification.WEEKLY_FILENAME
    weekly = json.loads(sidecar.read_text(encoding="utf-8"))
    weekly[field] = "2026-10-13T00:00:00"
    write_json(sidecar, weekly)
    result = readback(staging)
    problem = result["weeklyVerification"]["problem"]
    assert result["weeklyVerification"]["status"] == "invalid"
    assert f"{field} must include a timezone" in problem


def _defer(tmp_path):
    live = _build_palace(tmp_path / "live")
    staging = tmp_path / "generations" / "pending"
    backup.stage_palace_snapshot(live, staging, use_maintenance_marker=False, verify=False)
    return live, staging


def _drop_recorded_structure(staging):
    manifest_path = staging / backup.STAGING_MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "structure" in manifest["sqliteSnapshot"]
    del manifest["sqliteSnapshot"]["structure"]
    write_json(manifest_path, manifest)
    return manifest


def test_legacy_deferred_manifest_without_structure_stays_complete(tmp_path):
    _, staging = _defer(tmp_path)
    _drop_recorded_structure(staging)
    result = backup.verify_staged_snapshot(staging)
    assert result["status"] == "complete", result.get("verification", result)
    assert result["sqliteSnapshot"]["quickCheck"] == "ok"
    proof = result["sqliteSnapshot"]["structureProof"]
    assert proof == "legacy-manifest-without-recorded-structure"
    assert "structure" not in result["sqliteSnapshot"]


def test_recorded_structure_mismatch_still_fails_deferred_verify(tmp_path):
    _, staging = _defer(tmp_path)
    manifest_path = staging / backup.STAGING_MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["sqliteSnapshot"]["structure"]["pageCount"] += 1
    write_json(manifest_path, manifest)
    result = backup.verify_staged_snapshot(staging)
    assert result["status"] == "error"
    assert "structural check mismatch" in result["verification"]["message"]


def test_legacy_deferred_manifest_still_rejects_damaged_pages(tmp_path):
    _, staging = _defer(tmp_path)
    _drop_recorded_structure(staging)
    damaged_page(staging / "palace" / "chroma.sqlite3", "embeddings")
    result = backup.verify_staged_snapshot(staging)
    assert result["status"] == "error"
    assert "quick check" in result["verification"]["message"]
    assert "structural check mismatch" not in result["verification"]["message"]
