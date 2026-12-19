"""
test_mcp_server.py — Tests for the MCP server tool handlers and dispatch.

Tests each tool handler directly (unit-level) and the handle_request
dispatch layer (integration-level). Uses isolated palace + KG fixtures
via monkeypatch to avoid touching real data.
"""

from datetime import datetime
import json
import os
from pathlib import Path
import sys
import threading
import time

import pytest

from mempalace.backends.chroma import ChromaBackend


@pytest.fixture(autouse=True)
def _healthy_disposable_hnsw_probe(monkeypatch):
    """Keep handler tests focused unless they explicitly replace the probe."""
    from mempalace import mcp_server

    monkeypatch.setattr(
        mcp_server,
        "hnsw_capacity_status",
        lambda *_args, **_kwargs: {
            "diverged": False,
            "status": "ok",
            "message": "disposable capacity ok",
            "sqlite_count": 0,
            "hnsw_count": 0,
            "divergence": 0,
        },
    )
    mcp_server._invalidate_hnsw_capacity_probe_cache()
    yield
    mcp_server._invalidate_hnsw_capacity_probe_cache()


def _patch_mcp_server(monkeypatch, config, kg):
    """Patch the mcp_server module globals to use test fixtures."""
    from mempalace import mcp_server

    monkeypatch.setattr(mcp_server, "_config", config)
    monkeypatch.setattr(mcp_server, "_kg", kg)


def _get_collection(palace_path, create=False):
    """Helper to get collection from test palace.

    Returns (client, collection) so callers can clean up the client
    when they are done.
    """

    client = ChromaBackend.make_client(palace_path)
    if create:
        return (
            client,
            client.get_or_create_collection("mempalace_drawers", metadata={"hnsw:space": "cosine"}),
        )
    return client, client.get_collection("mempalace_drawers")


# ── Protocol Layer ──────────────────────────────────────────────────────


class TestHandleRequest:
    def test_initialize(self):
        from mempalace.mcp_server import handle_request

        resp = handle_request({"method": "initialize", "id": 1, "params": {}})
        assert resp["result"]["serverInfo"]["name"] == "mempalace"
        assert resp["id"] == 1

    def test_initialize_negotiates_client_version(self):
        from mempalace.mcp_server import handle_request

        resp = handle_request(
            {
                "method": "initialize",
                "id": 1,
                "params": {"protocolVersion": "2025-11-25"},
            }
        )
        assert resp["result"]["protocolVersion"] == "2025-11-25"

    def test_initialize_negotiates_older_supported_version(self):
        from mempalace.mcp_server import handle_request

        resp = handle_request(
            {
                "method": "initialize",
                "id": 1,
                "params": {"protocolVersion": "2025-03-26"},
            }
        )
        assert resp["result"]["protocolVersion"] == "2025-03-26"

    def test_initialize_unknown_version_falls_back_to_latest(self):
        from mempalace.mcp_server import handle_request

        resp = handle_request(
            {
                "method": "initialize",
                "id": 1,
                "params": {"protocolVersion": "9999-12-31"},
            }
        )
        from mempalace.mcp_server import SUPPORTED_PROTOCOL_VERSIONS

        assert resp["result"]["protocolVersion"] == SUPPORTED_PROTOCOL_VERSIONS[0]

    def test_initialize_missing_version_uses_oldest(self):
        from mempalace.mcp_server import handle_request, SUPPORTED_PROTOCOL_VERSIONS

        resp = handle_request({"method": "initialize", "id": 1, "params": {}})
        assert resp["result"]["protocolVersion"] == SUPPORTED_PROTOCOL_VERSIONS[-1]

    def test_notifications_initialized_returns_none(self):
        from mempalace.mcp_server import handle_request

        resp = handle_request({"method": "notifications/initialized", "id": None, "params": {}})
        assert resp is None

    def test_ping_returns_empty_result(self):
        from mempalace.mcp_server import handle_request

        resp = handle_request({"method": "ping", "id": 11, "params": {}})
        assert resp["id"] == 11
        assert resp["result"] == {}

    def test_tools_list(self):
        from mempalace.mcp_server import handle_request

        resp = handle_request({"method": "tools/list", "id": 2, "params": {}})
        tools = resp["result"]["tools"]
        names = {t["name"] for t in tools}
        assert "mempalace_status" in names
        assert "mempalace_search" in names
        assert "mempalace_add_drawer" in names
        assert "mempalace_kg_add" in names

    def test_null_arguments_does_not_hang(self, monkeypatch, config, palace_path, seeded_kg):
        """Sending arguments: null should return a result, not hang (#394)."""
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import handle_request

        _client, _col = _get_collection(palace_path, create=True)
        del _client
        resp = handle_request(
            {
                "method": "tools/call",
                "id": 10,
                "params": {"name": "mempalace_status", "arguments": None},
            }
        )
        assert "error" not in resp
        assert resp["result"] is not None

    def test_unknown_tool(self):
        from mempalace.mcp_server import handle_request

        resp = handle_request(
            {
                "method": "tools/call",
                "id": 3,
                "params": {"name": "nonexistent_tool", "arguments": {}},
            }
        )
        assert resp["error"]["code"] == -32601

    def test_unknown_method(self):
        from mempalace.mcp_server import handle_request

        resp = handle_request({"method": "unknown/method", "id": 4, "params": {}})
        assert resp["error"]["code"] == -32601

    def test_any_notification_returns_none(self):
        """All notifications/* methods should return None (no response)."""
        from mempalace.mcp_server import handle_request

        for method in [
            "notifications/initialized",
            "notifications/cancelled",
            "notifications/progress",
            "notifications/roots/list_changed",
        ]:
            resp = handle_request({"method": method, "params": {}})
            assert resp is None, f"{method} should return None"

    def test_unknown_method_no_id_returns_none(self):
        """Messages without id (notifications) must never get a response."""
        from mempalace.mcp_server import handle_request

        resp = handle_request({"method": "unknown/thing", "params": {}})
        assert resp is None

    def test_malformed_method_none(self):
        """method=None or missing should not crash."""
        from mempalace.mcp_server import handle_request

        # Explicit None
        resp = handle_request({"method": None, "params": {}})
        assert resp is None  # no id → no response

        # Missing method entirely
        resp = handle_request({"params": {}})
        assert resp is None

        # method=None with id → should return error, not crash
        resp = handle_request({"method": None, "id": 99, "params": {}})
        assert resp["error"]["code"] == -32601

    def test_tools_call_dispatches(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import handle_request

        # Create a collection so status works
        _client, _col = _get_collection(palace_path, create=True)
        del _client

        resp = handle_request(
            {
                "method": "tools/call",
                "id": 5,
                "params": {"name": "mempalace_status", "arguments": {}},
            }
        )
        assert "result" in resp
        content = json.loads(resp["result"]["content"][0]["text"])
        assert "total_drawers" in content


# ── Read Tools ──────────────────────────────────────────────────────────


class TestReadTools:
    def test_concurrent_status_single_flights_hnsw_capacity_probe(self, monkeypatch, config, kg):
        from mempalace import mcp_server

        _patch_mcp_server(monkeypatch, config, kg)
        mcp_server._invalidate_hnsw_capacity_probe_cache()
        monkeypatch.setattr(mcp_server, "_vector_disabled", False)
        monkeypatch.setattr(mcp_server, "_vector_disabled_reason", "")
        calls = 0
        calls_lock = threading.Lock()
        probe_started = threading.Event()
        release_probe = threading.Event()

        def slow_probe(*_args, **_kwargs):
            nonlocal calls
            with calls_lock:
                calls += 1
            probe_started.set()
            assert release_probe.wait(timeout=3)
            return {
                "diverged": False,
                "status": "ok",
                "message": "capacity ok",
                "sqlite_count": 0,
                "hnsw_count": 0,
                "divergence": 0,
            }

        class EmptyCollection:
            def count(self):
                return 0

        monkeypatch.setattr(mcp_server, "hnsw_capacity_status", slow_probe)
        monkeypatch.setattr(
            mcp_server,
            "_get_collection",
            lambda create=False, with_embedding=True: EmptyCollection(),
        )
        start = threading.Barrier(5)
        results = []
        errors = []

        def status_worker():
            try:
                start.wait(timeout=3)
                results.append(mcp_server.tool_status())
            except BaseException as exc:
                errors.append(exc)

        workers = [threading.Thread(target=status_worker) for _ in range(4)]
        for worker in workers:
            worker.start()
        start.wait(timeout=3)
        assert probe_started.wait(timeout=3)
        time.sleep(0.1)
        assert calls == 1
        release_probe.set()
        for worker in workers:
            worker.join(timeout=3)

        assert errors == []
        assert all(not worker.is_alive() for worker in workers)
        assert calls == 1
        assert len(results) == 4
        assert all(result["total_drawers"] == 0 for result in results)

        mcp_server.tool_status()
        assert calls == 1

    def test_hnsw_stuck_probe_has_bounded_flight_and_late_result_is_ignored(
        self, monkeypatch, config, kg
    ):
        from mempalace import mcp_server

        _patch_mcp_server(monkeypatch, config, kg)
        mcp_server._invalidate_hnsw_capacity_probe_cache()
        monkeypatch.setattr(mcp_server, "_vector_disabled", False)
        monkeypatch.setattr(mcp_server, "_vector_disabled_reason", "")
        monkeypatch.setattr(mcp_server, "_HNSW_CAPACITY_PROBE_TIMEOUT_SECONDS", 0.05)
        probe_started = threading.Event()
        release_probe = threading.Event()
        calls = 0

        def blocked_probe(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            probe_started.set()
            assert release_probe.wait(timeout=3)
            return {"diverged": False, "status": "ok", "message": "capacity ok"}

        monkeypatch.setattr(mcp_server, "hnsw_capacity_status", blocked_probe)
        started_at = time.monotonic()
        mcp_server._refresh_vector_disabled_flag(wait_timeout=None)
        elapsed = time.monotonic() - started_at

        assert probe_started.is_set()
        assert calls == 1
        assert mcp_server._vector_disabled is True
        assert "capacity probe" in mcp_server._vector_disabled_reason.lower()
        assert elapsed < 1
        with mcp_server._hnsw_capacity_condition:
            assert not mcp_server._hnsw_capacity_inflight

        release_probe.set()
        time.sleep(0.05)
        mcp_server._refresh_vector_disabled_flag()
        assert calls == 2
        assert mcp_server._vector_disabled is False

    def test_probe_slower_than_old_five_second_budget_keeps_vector_enabled(
        self, monkeypatch, config, kg
    ):
        """#51: a 5.5s probe must not disable vector search.

        The live probe was MEASURED at 4.1-5.4s (5.367 / 4.129 / 4.157s
        against the 1,030,543-drawer palace) while all three governing
        budgets were 5.0s, so the probe routinely lost its own race and
        flipped vector search to BM25-only across the whole palace -- 8
        disable + 8 re-enable transitions in one ~3h bridge lifetime.

        This test deliberately does NOT monkeypatch the timing constants:
        the shipped values are the thing under test. It sleeps 5.5s, which
        is above the old 5.0s waiter/lease and below the new 15.0s waiter,
        so it fails on the old constants and passes on the new ones.
        """
        from mempalace import mcp_server

        _patch_mcp_server(monkeypatch, config, kg)
        mcp_server._invalidate_hnsw_capacity_probe_cache()
        monkeypatch.setattr(mcp_server, "_vector_disabled", False)
        monkeypatch.setattr(mcp_server, "_vector_disabled_reason", "")
        monkeypatch.setattr(mcp_server, "_vector_disabled_code", "")

        def slow_but_healthy_probe(*_args, **_kwargs):
            time.sleep(5.5)
            return {
                "diverged": False,
                "status": "ok",
                "message": "HNSW 1,005,405 / sqlite 1,030,543 (within flush-lag tolerance)",
                "sqlite_count": 1_030_543,
                "hnsw_count": 1_005_405,
                "divergence": 25_138,
            }

        monkeypatch.setattr(mcp_server, "hnsw_capacity_status", slow_but_healthy_probe)
        mcp_server._refresh_vector_disabled_flag()

        assert mcp_server._vector_disabled is False, (
            "a 5.5s probe disabled vector search; probe budgets are back in the "
            f"self-racing regime (reason={mcp_server._vector_disabled_reason!r})"
        )
        assert mcp_server._vector_disabled_code == ""
        assert mcp_server._vector_capacity_status["status"] == "ok"

    def test_probe_budgets_are_asymmetric_and_exceed_measured_probe_cost(self):
        """The bug was three equal 5.0s constants; keep them from converging.

        Lease > waiter is the load-bearing relation: when they are equal a
        slow probe is torn down and restarted forever instead of surviving
        to populate the cache for the next caller.
        """
        from mempalace import mcp_server

        measured_worst_probe_seconds = 12.495  # observed under host contention
        assert (
            mcp_server._HNSW_CAPACITY_PROBE_TIMEOUT_SECONDS
            > mcp_server._HNSW_CAPACITY_WAITER_TIMEOUT_SECONDS
        )
        assert mcp_server._HNSW_CAPACITY_PROBE_TIMEOUT_SECONDS > measured_worst_probe_seconds
        # 5.4s was the slowest of three consecutive live read-only runs.
        assert mcp_server._HNSW_CAPACITY_WAITER_TIMEOUT_SECONDS > 5.4
        # Evidence must outlive its own refresh trigger, and the hard
        # ceiling must not exceed the 19.5-minute arithmetic cliff.
        assert (
            mcp_server._HNSW_CAPACITY_EVIDENCE_MAX_AGE_SECONDS
            > mcp_server._HNSW_CAPACITY_CACHE_TTL_SECONDS
        )
        assert mcp_server._HNSW_CAPACITY_EVIDENCE_MAX_AGE_SECONDS <= 900.0

    def test_wedged_probe_serves_bounded_stale_proof_then_fails_closed(
        self, monkeypatch, config, kg
    ):
        """#51: a wedged probe degrades to bounded staleness, not to BM25.

        Proven-healthy evidence is honoured only while the probe key still
        matches (palace bytes unchanged) and only up to
        ``_HNSW_CAPACITY_EVIDENCE_MAX_AGE_SECONDS``. Past the ceiling we
        still fail closed.
        """
        from mempalace import mcp_server

        _patch_mcp_server(monkeypatch, config, kg)
        mcp_server._invalidate_hnsw_capacity_probe_cache()
        monkeypatch.setattr(mcp_server, "_vector_disabled", False)
        monkeypatch.setattr(mcp_server, "_vector_disabled_reason", "")
        monkeypatch.setattr(mcp_server, "_vector_disabled_code", "")

        monkeypatch.setattr(
            mcp_server,
            "hnsw_capacity_status",
            lambda *_a, **_k: {
                "diverged": False,
                "status": "ok",
                "message": "within flush-lag tolerance",
                "sqlite_count": 1_030_543,
                "hnsw_count": 1_005_405,
                "divergence": 25_138,
            },
        )
        mcp_server._refresh_vector_disabled_flag()
        assert mcp_server._vector_disabled is False

        release = threading.Event()

        def wedged_probe(*_args, **_kwargs):
            assert release.wait(timeout=5)
            return {"diverged": False, "status": "ok", "message": "late"}

        # Soft TTL 0 => the proof is immediately due for refresh; a 50ms
        # lease => the refresh probe is always declared wedged.
        monkeypatch.setattr(mcp_server, "hnsw_capacity_status", wedged_probe)
        monkeypatch.setattr(mcp_server, "_HNSW_CAPACITY_CACHE_TTL_SECONDS", 0.0)
        monkeypatch.setattr(mcp_server, "_HNSW_CAPACITY_PROBE_TIMEOUT_SECONDS", 0.05)
        # time.monotonic() has ~15.6ms granularity on Windows, so a
        # zero-second TTL is only past-due once the clock has actually
        # ticked. Sleep past one tick rather than relying on sub-tick ages.
        time.sleep(0.05)

        try:
            mcp_server._refresh_vector_disabled_flag()
            assert mcp_server._vector_disabled is False, (
                "a wedged probe disabled vector search even though key-exact "
                "proven evidence was inside the staleness ceiling"
            )
            assert mcp_server._vector_capacity_status["evidence_stale"] is True
            assert (
                mcp_server._vector_capacity_status["evidence_degraded_by"] == "probe_lease_expired"
            )

            # Past the hard ceiling the same wedged probe must fail closed.
            monkeypatch.setattr(mcp_server, "_HNSW_CAPACITY_EVIDENCE_MAX_AGE_SECONDS", 0.0)
            mcp_server._refresh_vector_disabled_flag()
            assert mcp_server._vector_disabled is True
            assert mcp_server._vector_disabled_code == "probe_lease_expired"
        finally:
            release.set()

    def test_confirmed_divergence_disables_even_with_recent_healthy_proof(
        self, monkeypatch, config, kg
    ):
        """The fix must not become "always enabled" (#1222 guard).

        A probe that actually read the palace and found divergence must
        clear the proven-healthy record, disable vector search, and leave
        no stale proof behind for a later wedged probe to coast on.
        """
        from mempalace import mcp_server

        _patch_mcp_server(monkeypatch, config, kg)
        mcp_server._invalidate_hnsw_capacity_probe_cache()
        monkeypatch.setattr(mcp_server, "_vector_disabled", False)
        monkeypatch.setattr(mcp_server, "_vector_disabled_reason", "")
        monkeypatch.setattr(mcp_server, "_vector_disabled_code", "")

        monkeypatch.setattr(
            mcp_server,
            "hnsw_capacity_status",
            lambda *_a, **_k: {
                "diverged": False,
                "status": "ok",
                "message": "within flush-lag tolerance",
                "sqlite_count": 200_000,
                "hnsw_count": 199_000,
                "divergence": 1_000,
            },
        )
        mcp_server._refresh_vector_disabled_flag()
        assert mcp_server._vector_disabled is False
        assert mcp_server._hnsw_capacity_proven is not None

        # The #1222 shape: sqlite at 200K, HNSW frozen at 16 384. Expire the
        # per-key cache entry the way a TTL lapse does, WITHOUT clearing the
        # proven record -- that is the state in which stale evidence could
        # wrongly outrank a live negative.
        monkeypatch.setattr(
            mcp_server,
            "hnsw_capacity_status",
            lambda *_a, **_k: {
                "diverged": True,
                "status": "diverged",
                "message": "HNSW 16,384 / sqlite 200,000 - run mempalace repair",
                "sqlite_count": 200_000,
                "hnsw_count": 16_384,
                "divergence": 183_616,
            },
        )
        with mcp_server._hnsw_capacity_condition:
            mcp_server._hnsw_capacity_cache.clear()

        mcp_server._refresh_vector_disabled_flag()

        assert mcp_server._vector_disabled is True, (
            "confirmed divergence did not disable vector search -- the #1222 "
            "segfault guard is inert"
        )
        assert mcp_server._vector_disabled_code == "divergence_confirmed"
        assert "16,384" in mcp_server._vector_disabled_reason
        assert mcp_server._hnsw_capacity_proven is None

        # And a wedged probe afterwards must stay closed: there is no
        # surviving proof to coast on.
        release = threading.Event()

        def wedged_probe(*_args, **_kwargs):
            assert release.wait(timeout=5)
            return {"diverged": False, "status": "ok", "message": "late"}

        monkeypatch.setattr(mcp_server, "hnsw_capacity_status", wedged_probe)
        monkeypatch.setattr(mcp_server, "_HNSW_CAPACITY_PROBE_TIMEOUT_SECONDS", 0.05)
        with mcp_server._hnsw_capacity_condition:
            mcp_server._hnsw_capacity_cache.clear()
        try:
            mcp_server._refresh_vector_disabled_flag()
            assert mcp_server._vector_disabled is True
            assert mcp_server._vector_disabled_code == "probe_lease_expired"
        finally:
            release.set()

    def test_hnsw_cached_probe_exception_fails_vector_disabled(self, monkeypatch, config, kg):
        from mempalace import mcp_server

        _patch_mcp_server(monkeypatch, config, kg)
        mcp_server._invalidate_hnsw_capacity_probe_cache()
        monkeypatch.setattr(mcp_server, "_vector_disabled", False)
        monkeypatch.setattr(mcp_server, "_vector_disabled_reason", "")

        def failed_probe(*_args, **_kwargs):
            raise RuntimeError("probe failed")

        monkeypatch.setattr(mcp_server, "hnsw_capacity_status", failed_probe)
        mcp_server._refresh_vector_disabled_flag()

        assert mcp_server._vector_disabled is True
        assert "probe failed" in mcp_server._vector_disabled_reason

    def test_hnsw_unknown_status_fails_closed_without_opening_chroma(
        self, monkeypatch, config, palace_path, kg
    ):

        from mempalace import mcp_server

        _patch_mcp_server(monkeypatch, config, kg)
        client = ChromaBackend.make_client(palace_path)
        del client
        mcp_server._invalidate_hnsw_capacity_probe_cache()
        monkeypatch.setattr(mcp_server, "_vector_disabled", False)
        monkeypatch.setattr(
            mcp_server,
            "hnsw_capacity_status",
            lambda *_args, **_kwargs: {
                "diverged": False,
                "status": "unknown",
                "message": "HNSW metadata unreadable",
                "sqlite_count": 0,
                "hnsw_count": None,
                "divergence": None,
            },
        )

        result = mcp_server.tool_status()

        assert result["vector_disabled"] is True
        assert "unreadable" in result["vector_disabled_reason"]
        assert mcp_server._vector_disabled is True

        monkeypatch.setattr(
            mcp_server.ChromaBackend,
            "make_client",
            staticmethod(lambda *_args, **_kwargs: pytest.fail("Chroma must stay closed")),
        )
        assert mcp_server._get_collection() is None

    def test_hnsw_probe_cache_key_tracks_db_file_and_segment_metadata_identity(
        self, monkeypatch, palace_path
    ):
        from mempalace import mcp_server

        segment_id = "00000000-0000-4000-8000-000000000123"
        db_path = str(Path(palace_path) / "chroma.sqlite3")
        metadata_path = str(Path(palace_path) / segment_id / "index_metadata.pickle")
        identities = {
            db_path: (7, 11, 101, 4096),
            metadata_path: (7, 12, 202, 512),
        }
        monkeypatch.setattr(mcp_server, "_vector_segment_id", lambda *_args: segment_id)
        monkeypatch.setattr(
            mcp_server,
            "_file_cache_identity",
            lambda path: identities.get(path, (None, None, None, None)),
        )

        initial = mcp_server._hnsw_capacity_probe_key(palace_path, "mempalace_drawers")
        identities[db_path] = (7, 99, 101, 4096)
        replaced_db = mcp_server._hnsw_capacity_probe_key(palace_path, "mempalace_drawers")
        identities[metadata_path] = (7, 12, 303, 512)
        changed_hnsw = mcp_server._hnsw_capacity_probe_key(palace_path, "mempalace_drawers")

        assert replaced_db != initial
        assert changed_hnsw != replaced_db

    def test_status_cold_start_no_collection(self, monkeypatch, config, palace_path, kg):
        """Status on a valid palace with no ChromaDB collection yet (#830).

        After `mempalace init`, chroma.sqlite3 exists but the mempalace_drawers
        collection has not been created (no mine or add_drawer yet).  Status
        should return total_drawers: 0, not 'No palace found'.
        """

        _patch_mcp_server(monkeypatch, config, kg)
        # Create the DB file (init does this) but NOT the collection
        client = ChromaBackend.make_client(palace_path)
        del client
        from mempalace.mcp_server import tool_status

        result = tool_status()
        assert "error" not in result, f"cold-start should not error: {result}"
        assert result["total_drawers"] == 0
        check_client = ChromaBackend.make_client(palace_path)
        assert "mempalace_drawers" not in {
            collection.name for collection in check_client.list_collections()
        }

    def test_status_empty_palace(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        _client, _col = _get_collection(palace_path, create=True)
        del _client
        from mempalace.mcp_server import tool_status

        result = tool_status()
        assert result["total_drawers"] == 0
        assert result["wings"] == {}

    def test_status_with_data(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_status

        result = tool_status()
        assert result["total_drawers"] == 4
        assert "project" in result["wings"]
        assert "notes" in result["wings"]

    def test_status_large_palace_skips_metadata_scan(self, monkeypatch, config, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        class LargeCollection:
            def count(self):
                return 10001

        def fail_metadata(*_args, **_kwargs):
            raise AssertionError("_get_cached_metadata should not run for large palaces")

        monkeypatch.setattr(
            mcp_server,
            "_get_collection",
            lambda create=False, with_embedding=True: LargeCollection(),
        )
        monkeypatch.setattr(mcp_server, "_get_cached_metadata", fail_metadata)

        result = mcp_server.tool_status()

        assert result["total_drawers"] == 10001
        assert result["note"] == "Palace too large for real-time wing/room breakdown."
        assert result["wings"] == {}
        assert result["rooms"] == {}
        assert "error" not in result

    def test_status_does_not_resolve_embedding_function(self, monkeypatch, config, palace_path, kg):

        _patch_mcp_server(monkeypatch, config, kg)
        client = ChromaBackend.make_client(palace_path)
        del client
        from mempalace import mcp_server

        def fail_resolve():
            raise AssertionError("tool_status should not resolve embedding functions")

        monkeypatch.setattr(
            mcp_server.ChromaBackend,
            "_resolve_embedding_function",
            staticmethod(fail_resolve),
        )

        result = mcp_server.tool_status()

        assert result["total_drawers"] == 0
        assert "error" not in result

    def test_status_handles_none_metadata_without_partial(
        self, monkeypatch, config, palace_path, kg
    ):
        """tool_status must not crash or go partial when the metadata cache
        returns a ``None`` entry — palaces can contain drawers with no
        metadata (older mining paths, third-party writes). Before the guard,
        ``m.get("wing")`` raised AttributeError mid-tally and the result
        carried ``"error"`` + ``"partial": True`` even though the data was
        perfectly fetchable."""
        from unittest.mock import patch as _patch

        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_status

        # Inject a metadata cache where one entry is None
        with _patch("mempalace.mcp_server._get_collection") as mock_get_col:
            fake_col = type("C", (), {"count": lambda self: 2})()
            mock_get_col.return_value = fake_col
            with _patch(
                "mempalace.mcp_server._get_cached_metadata",
                return_value=[{"wing": "proj", "room": "r"}, None],
            ):
                result = tool_status()

        # The None-metadata drawer falls under 'unknown/unknown' — no crash,
        # no partial flag.
        assert "error" not in result
        assert result.get("partial") is not True
        assert result["total_drawers"] == 2
        assert result["wings"].get("proj") == 1
        assert result["wings"].get("unknown") == 1

    def test_list_wings(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_list_wings

        result = tool_list_wings()
        assert result["wings"]["project"] == 3
        assert result["wings"]["notes"] == 1

    def test_list_rooms_all(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_list_rooms

        result = tool_list_rooms()
        assert "backend" in result["rooms"]
        assert "frontend" in result["rooms"]
        assert "planning" in result["rooms"]

    def test_list_rooms_filtered(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_list_rooms

        result = tool_list_rooms(wing="project")
        assert "backend" in result["rooms"]
        assert "planning" not in result["rooms"]

    def test_get_taxonomy(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_get_taxonomy

        result = tool_get_taxonomy()
        assert result["taxonomy"]["project"]["backend"] == 2
        assert result["taxonomy"]["project"]["frontend"] == 1
        assert result["taxonomy"]["notes"]["planning"] == 1

    def test_no_palace_returns_error(self, monkeypatch, config, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_status

        result = tool_status()
        assert "error" in result


# ── Search Tool ─────────────────────────────────────────────────────────


class TestSearchTool:
    def test_search_basic(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_search

        result = tool_search(query="JWT authentication tokens")
        assert "results" in result
        assert len(result["results"]) > 0
        # Top result should be the auth drawer
        top = result["results"][0]
        assert "JWT" in top["text"] or "authentication" in top["text"].lower()

    def test_search_with_wing_filter(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_search

        result = tool_search(query="planning", wing="notes")
        assert all(r["wing"] == "notes" for r in result["results"])

    def test_search_with_room_filter(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_search

        result = tool_search(query="database", room="backend")
        assert all(r["room"] == "backend" for r in result["results"])

    def test_search_min_similarity_backwards_compat(
        self, monkeypatch, config, palace_path, seeded_collection, kg
    ):
        """Old min_similarity param still works via backwards-compat shim."""
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_search

        # Old name should work
        result = tool_search(query="JWT", min_similarity=1.5)
        assert "results" in result

        # Old name takes precedence when both provided
        result_strict = tool_search(query="JWT", max_distance=999.0, min_similarity=0.01)
        result_loose = tool_search(query="JWT", max_distance=0.01, min_similarity=999.0)
        assert len(result_strict["results"]) <= len(result_loose["results"])

    def test_list_rooms_rejects_invalid_wing(self, monkeypatch, config, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        monkeypatch.setattr(mcp_server, "_get_collection", lambda: pytest.fail())

        result = mcp_server.tool_list_rooms(wing="../etc/passwd")
        assert "error" in result

    def test_search_rejects_invalid_room(self, monkeypatch, config, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        monkeypatch.setattr(mcp_server, "search_memories", lambda: pytest.fail())

        result = mcp_server.tool_search(query="JWT", room="../backend")
        assert "error" in result

    def test_list_drawers_rejects_invalid_wing(self, monkeypatch, config, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        monkeypatch.setattr(mcp_server, "_get_collection", lambda: pytest.fail())

        result = mcp_server.tool_list_drawers(wing="../notes")
        assert "error" in result

    def test_find_tunnels_rejects_invalid_wing(self, monkeypatch, config, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        monkeypatch.setattr(mcp_server, "_get_collection", lambda: pytest.fail())

        result = mcp_server.tool_find_tunnels(wing_a="../project")
        assert "error" in result

    def test_wal_redacts_sensitive_fields(self, monkeypatch, config, kg, tmp_path):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        wal_file = tmp_path / "write_log.jsonl"
        monkeypatch.setattr(mcp_server, "_WAL_FILE", wal_file)

        mcp_server._wal_log(
            "test",
            {"content": "secret note", "query": "private search", "safe": "ok"},
        )

        entry = json.loads(wal_file.read_text().strip())
        assert entry["params"]["content"].startswith("[REDACTED")
        assert entry["params"]["query"].startswith("[REDACTED")
        assert entry["params"]["safe"] == "ok"


# ── Write Tools ─────────────────────────────────────────────────────────


class TestWriteTools:
    def test_mcp_mutations_use_managed_palace_lock(self, monkeypatch, config, kg):
        from mempalace import mcp_server

        _patch_mcp_server(monkeypatch, config, kg)
        captured = {}

        class Scope:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        def fake_scope(palace_path, *, lock_factory):
            captured["palace_path"] = palace_path
            captured["lock_factory"] = lock_factory
            return Scope()

        monkeypatch.setattr(mcp_server, "managed_write_scope", fake_scope)

        result = mcp_server.tool_update_drawer("noop", content=None, wing=None, room=None)

        assert result == {"success": True, "drawer_id": "noop", "noop": True}
        assert captured == {
            "palace_path": config.palace_path,
            "lock_factory": mcp_server.mine_palace_lock,
        }

    def test_add_drawer(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        _client, _col = _get_collection(palace_path, create=True)
        del _client
        from mempalace.mcp_server import tool_add_drawer

        result = tool_add_drawer(
            wing="test_wing",
            room="test_room",
            content="This is a test memory about Python decorators and metaclasses.",
            source_id="test-note-1",
        )
        assert result["success"] is True, result
        assert result["wing"] == "test_wing"
        assert result["room"] == "test_room"
        assert result["drawer_id"].startswith("drawer_mcp_")
        assert result["receipt_id"]

        _client, collection = _get_collection(palace_path)
        stored = collection.get(ids=[result["drawer_id"]], include=["metadatas"])
        assert "test-note-1" not in stored["metadatas"][0]["source_file"]
        assert stored["metadatas"][0]["mcp_semantic_metadata_hash"]
        del _client

    def test_add_drawer_preserves_old_positional_argument_order(
        self, monkeypatch, config, palace_path, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_add_drawer

        four_args = tool_add_drawer("wing", "room", "content", "legacy.txt")
        five_args = tool_add_drawer("wing", "room", "content", "legacy.txt", "legacy-agent")

        assert four_args["success"] is False
        assert five_args["success"] is False
        assert "source_id is required" in four_args["error"]
        assert "source_id is required" in five_args["error"]

    def test_mutation_schemas_keep_source_id_transitionally_optional(self):
        from mempalace.mcp_server import TOOLS

        for name in (
            "mempalace_add_drawer",
            "mempalace_update_drawer",
            "mempalace_delete_drawer",
        ):
            schema = TOOLS[name]["input_schema"]
            assert "source_id" in schema["properties"]
            assert "source_id" not in schema.get("required", [])

    def test_add_drawer_duplicate_detection(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        _client, _col = _get_collection(palace_path, create=True)
        del _client
        from mempalace.mcp_server import tool_add_drawer

        content = "This is a unique test memory about Rust ownership and borrowing."
        result1 = tool_add_drawer(wing="w", room="r", content=content, source_id="rust-note")
        assert result1["success"] is True

        result2 = tool_add_drawer(wing="w", room="r", content=content, source_id="rust-note")
        assert result2["success"] is True
        assert result2["reason"] == "already_exists"
        assert result2["drawer_id"] == result1["drawer_id"]
        assert result2["receipt_id"] != result1["receipt_id"]

    def test_add_drawer_shared_header_no_collision(self, monkeypatch, config, palace_path, kg):
        """Documents sharing a >100-char header must get distinct IDs (full-content hash)."""
        _patch_mcp_server(monkeypatch, config, kg)
        _client, _col = _get_collection(palace_path, create=True)
        del _client
        from mempalace.mcp_server import tool_add_drawer

        header = "# ACME Corp Knowledge Base\n**Project:** Alpha | **Team:** Backend | **Status:** Active\n\n"
        doc1 = (
            header
            + "Decision: Use PostgreSQL for primary storage. Rationale: ACID compliance required."
        )
        doc2 = header + "Decision: Use Redis for session caching. Rationale: sub-ms latency needed."

        result1 = tool_add_drawer(
            wing="work", room="decisions", content=doc1, source_id="decision-postgres"
        )
        result2 = tool_add_drawer(
            wing="work", room="decisions", content=doc2, source_id="decision-redis"
        )

        assert result1["success"] is True
        assert result2["success"] is True
        assert result1["drawer_id"] != result2["drawer_id"], (
            "Documents with shared header but different content must have distinct drawer IDs"
        )

    def test_delete_drawer(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_add_drawer, tool_delete_drawer
        from mempalace.write_receipts import ReceiptStore

        created = tool_add_drawer(
            wing="work",
            room="decisions",
            content="Delete this managed note.",
            source_id="delete-me",
        )
        assert created["success"] is True
        before = seeded_collection.get(
            ids=[created["drawer_id"]], include=["documents", "metadatas"]
        )
        source_identity = before["metadatas"][0]["write_source_identity"]
        store = ReceiptStore(palace_path)
        prior = store.find_current(source_identity)
        assert prior["receipt_id"] == created["receipt_id"]

        result = tool_delete_drawer(created["drawer_id"], source_id="delete-me")
        assert result["success"] is True
        assert result["reason"] == "deleted"
        assert seeded_collection.get(ids=[created["drawer_id"]])["ids"] == []
        current = store.find_current(source_identity)
        assert current["receipt_id"] == result["receipt_id"]
        assert current["disposition"] == "ZERO_OUTPUT"
        assert store.invalidations_for(prior["receipt_id"])

        repeated = tool_delete_drawer(created["drawer_id"], source_id="delete-me")
        assert repeated["success"] is True
        assert repeated["reason"] == "already_deleted"
        assert repeated["receipt_id"] == result["receipt_id"]

    def test_repeated_delete_rejects_foreign_row_at_tombstoned_id(
        self, monkeypatch, config, palace_path, seeded_collection, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_add_drawer, tool_delete_drawer

        created = tool_add_drawer(
            wing="work",
            room="deletion",
            content="Delete this then detect target reuse.",
            source_id="delete-foreign-reuse",
        )
        assert created["success"] is True
        deleted = tool_delete_drawer(
            created["drawer_id"],
            source_id="delete-foreign-reuse",
        )
        assert deleted["success"] is True
        seeded_collection.add(
            ids=[created["drawer_id"]],
            documents=["foreign unreceipted replacement"],
            metadatas=[{"wing": "foreign", "room": "foreign"}],
        )

        repeated = tool_delete_drawer(
            created["drawer_id"],
            source_id="delete-foreign-reuse",
        )

        assert repeated["success"] is False
        assert "present" in repeated["error"]
        assert seeded_collection.get(ids=[created["drawer_id"]])["ids"] == [created["drawer_id"]]

    def test_delete_drawer_not_found(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_delete_drawer

        result = tool_delete_drawer("nonexistent_drawer", source_id="missing-note")
        assert result["success"] is False

    def test_legacy_drawer_mutations_require_provenance_migration(
        self, monkeypatch, config, palace_path, seeded_collection, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_delete_drawer, tool_update_drawer

        updated = tool_update_drawer(
            "drawer_proj_backend_aaa",
            content="must not overwrite legacy data",
            source_id="invented-after-the-fact",
        )
        deleted = tool_delete_drawer(
            "drawer_proj_backend_aaa",
            source_id="invented-after-the-fact",
        )

        assert updated["success"] is False
        assert deleted["success"] is False
        assert "provenance migration" in updated["error"]
        assert "provenance migration" in deleted["error"]
        assert seeded_collection.get(ids=["drawer_proj_backend_aaa"])["ids"] == [
            "drawer_proj_backend_aaa"
        ]

    def test_check_duplicate(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_check_duplicate

        # Exact match text from seeded_collection should be flagged
        result = tool_check_duplicate(
            "The authentication module uses JWT tokens for session management. "
            "Tokens expire after 24 hours. Refresh tokens are stored in HttpOnly cookies.",
            threshold=0.5,
        )
        assert result["is_duplicate"] is True

        # Unrelated content should not be flagged
        result = tool_check_duplicate(
            "Black holes emit Hawking radiation at the event horizon.",
            threshold=0.99,
        )
        assert result["is_duplicate"] is False

    def test_check_duplicate_short_circuits_when_vector_disabled(self, monkeypatch):
        from mempalace import mcp_server

        monkeypatch.setattr(
            mcp_server,
            "hnsw_capacity_status",
            lambda *_args, **_kwargs: {"diverged": True, "message": "capacity mismatch"},
        )

        def fail_get_collection():
            raise AssertionError("_get_collection must not run when vector search is disabled")

        monkeypatch.setattr(mcp_server, "_get_collection", fail_get_collection)
        result = mcp_server.tool_check_duplicate("content")

        assert result["is_duplicate"] is False
        assert result["vector_disabled"] is True
        assert result["vector_disabled_reason"] == "capacity mismatch"

    def test_get_drawer(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_get_drawer

        result = tool_get_drawer("drawer_proj_backend_aaa")
        assert result["drawer_id"] == "drawer_proj_backend_aaa"
        assert result["wing"] == "project"
        assert result["room"] == "backend"
        assert "JWT tokens" in result["content"]

    def test_get_drawer_not_found(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_get_drawer

        result = tool_get_drawer("nonexistent_drawer")
        assert "error" in result

    def test_get_drawer_does_not_leak_absolute_source_file_path(
        self, monkeypatch, config, palace_path, collection, kg
    ):
        """tool_get_drawer must not expose the absolute filesystem path
        that the miners write into ``source_file``. Same threat class as
        the palace_path leak in mempalace_status: in nested-agent or
        multi-server MCP topologies the client is a separate trust
        domain, and the directory layout of the host has no documented
        client-side use. Basename is enough for citation."""
        _patch_mcp_server(monkeypatch, config, kg)

        secret_dir = "/private/home/alice/secret-research/2026"
        absolute_source = f"{secret_dir}/notes.md"
        collection.add(
            ids=["drawer_leak_probe"],
            documents=["verbatim drawer body for leak probe"],
            metadatas=[
                {
                    "wing": "research",
                    "room": "notes",
                    "source_file": absolute_source,
                    "chunk_index": 0,
                    "added_by": "miner",
                    "filed_at": "2026-05-03T00:00:00",
                }
            ],
        )

        from mempalace.mcp_server import tool_get_drawer

        result = tool_get_drawer("drawer_leak_probe")
        assert result["drawer_id"] == "drawer_leak_probe"
        assert result["metadata"]["source_file"] == "notes.md"
        # Defense-in-depth: no field anywhere in the response should
        # contain the absolute path or its parent directory.
        serialized = json.dumps(result)
        assert absolute_source not in serialized
        assert secret_dir not in serialized

    def test_list_drawers(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_list_drawers

        result = tool_list_drawers()
        assert result["count"] == 4
        assert len(result["drawers"]) == 4

    def test_list_drawers_with_wing_filter(
        self, monkeypatch, config, palace_path, seeded_collection, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_list_drawers

        result = tool_list_drawers(wing="project")
        assert result["count"] == 3
        assert all(d["wing"] == "project" for d in result["drawers"])

    def test_list_drawers_with_room_filter(
        self, monkeypatch, config, palace_path, seeded_collection, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_list_drawers

        result = tool_list_drawers(wing="project", room="backend")
        assert result["count"] == 2
        assert all(d["room"] == "backend" for d in result["drawers"])

    def test_list_drawers_pagination(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_list_drawers

        result = tool_list_drawers(limit=2, offset=0)
        assert result["count"] == 2
        assert result["limit"] == 2
        assert result["offset"] == 0

    def test_list_drawers_negative_offset_clamped(
        self, monkeypatch, config, palace_path, seeded_collection, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_list_drawers

        result = tool_list_drawers(offset=-5)
        assert result["offset"] == 0

    def test_update_drawer_content(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_add_drawer, tool_get_drawer, tool_update_drawer

        created = tool_add_drawer(
            wing="project",
            room="backend",
            content="Original content about auth.",
            source_id="auth-note",
        )
        assert created["success"] is True
        result = tool_update_drawer(
            created["drawer_id"],
            content="Updated content about auth.",
            source_id="auth-note",
        )
        assert result["success"] is True
        assert result["receipt_id"] != created["receipt_id"]

        fetched = tool_get_drawer(created["drawer_id"])
        assert fetched["content"] == "Updated content about auth."

        repeated = tool_update_drawer(
            created["drawer_id"],
            content="Updated content about auth.",
            source_id="auth-note",
        )
        assert repeated["success"] is True
        assert repeated["reason"] == "unchanged"

    def test_update_drawer_wing_and_room(
        self, monkeypatch, config, palace_path, seeded_collection, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_add_drawer, tool_update_drawer

        created = tool_add_drawer(
            wing="old_wing",
            room="old_room",
            content="Move this managed drawer.",
            source_id="move-note",
        )
        before_embedding = seeded_collection.get(
            ids=[created["drawer_id"]], include=["embeddings"]
        )["embeddings"][0]
        result = tool_update_drawer(
            created["drawer_id"],
            wing="new_wing",
            room="new_room",
            source_id="move-note",
        )
        assert result["success"] is True, result
        assert result["wing"] == "new_wing"
        assert result["room"] == "new_room"
        after_embedding = seeded_collection.get(ids=[created["drawer_id"]], include=["embeddings"])[
            "embeddings"
        ][0]
        assert list(after_embedding) == pytest.approx(list(before_embedding))

    def test_add_retry_repairs_tampered_semantic_metadata(
        self, monkeypatch, config, palace_path, seeded_collection, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_add_drawer

        created = tool_add_drawer(
            wing="original_wing",
            room="original_room",
            content="Semantic metadata is part of source identity.",
            source_id="semantic-repair",
        )
        assert created["success"] is True
        row = seeded_collection.get(
            ids=[created["drawer_id"]],
            include=["metadatas"],
        )
        tampered = dict(row["metadatas"][0])
        tampered["wing"] = "tampered_wing"
        seeded_collection.update(ids=[created["drawer_id"]], metadatas=[tampered])

        repaired = tool_add_drawer(
            wing="original_wing",
            room="original_room",
            content="Semantic metadata is part of source identity.",
            source_id="semantic-repair",
        )

        assert repaired["success"] is True
        assert repaired["reason"] == "written"
        current = seeded_collection.get(
            ids=[created["drawer_id"]],
            include=["metadatas"],
        )["metadatas"][0]
        assert current["wing"] == "original_wing"

    def test_update_fails_when_managed_semantic_metadata_was_tampered(
        self, monkeypatch, config, palace_path, seeded_collection, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_add_drawer, tool_update_drawer

        created = tool_add_drawer(
            wing="work",
            room="integrity",
            content="Original managed content.",
            source_id="semantic-conflict",
        )
        row = seeded_collection.get(
            ids=[created["drawer_id"]],
            include=["metadatas"],
        )
        tampered = dict(row["metadatas"][0])
        tampered["room"] = "tampered"
        seeded_collection.update(ids=[created["drawer_id"]], metadatas=[tampered])

        result = tool_update_drawer(
            created["drawer_id"],
            content="Must not overwrite before provenance is repaired.",
            source_id="semantic-conflict",
        )

        assert result["success"] is False
        assert "attest" in result["error"] or "semantic" in result["error"]

    def test_update_drawer_not_found(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_update_drawer

        result = tool_update_drawer("nonexistent_drawer", content="hello", source_id="missing-note")
        assert result["success"] is False

    def test_mutating_drawer_tools_require_source_id(
        self, monkeypatch, config, palace_path, seeded_collection, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_add_drawer, tool_delete_drawer, tool_update_drawer

        assert not tool_add_drawer(wing="w", room="r", content="hello")["success"]
        assert not tool_update_drawer("drawer_proj_backend_aaa", content="hello")["success"]
        assert not tool_delete_drawer("drawer_proj_backend_aaa")["success"]

        created = tool_add_drawer(wing="w", room="r", content="owned content", source_id="owner-a")
        mismatched = tool_update_drawer(
            created["drawer_id"], content="must not write", source_id="owner-b"
        )
        assert mismatched["success"] is False
        assert "does not match" in mismatched["error"]

    def test_managed_update_failure_restores_prior_row_and_receipt(
        self, monkeypatch, config, palace_path, seeded_collection, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server
        from mempalace.write_receipts import ReceiptStore

        created = mcp_server.tool_add_drawer(
            wing="work",
            room="recovery",
            content="before failure",
            source_id="rollback-note",
        )
        assert created["success"] is True
        row = seeded_collection.get(ids=[created["drawer_id"]], include=["documents", "metadatas"])
        source_identity = row["metadatas"][0]["write_source_identity"]
        store = ReceiptStore(palace_path)
        prior = store.find_current(source_identity)
        collection_cls = type(mcp_server._collection_cache)
        real_add = collection_cls.add
        armed = {"value": True}

        def fail_once(self, **kwargs):
            if armed["value"] and kwargs.get("documents") == ["after failure"]:
                armed["value"] = False
                raise RuntimeError("simulated MCP write failure")
            return real_add(self, **kwargs)

        monkeypatch.setattr(collection_cls, "add", fail_once)
        failed = mcp_server.tool_update_drawer(
            created["drawer_id"],
            content="after failure",
            source_id="rollback-note",
        )

        assert failed["success"] is False
        assert "simulated MCP write failure" in failed["error"]
        restored = seeded_collection.get(
            ids=[created["drawer_id"]], include=["documents", "metadatas"]
        )
        assert restored["documents"] == ["before failure"]
        assert store.find_current(source_identity)["receipt_id"] == prior["receipt_id"]
        assert store.invalidations_for(prior["receipt_id"]) == []

    def test_update_drawer_noop(self, monkeypatch, config, palace_path, seeded_collection, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_update_drawer

        result = tool_update_drawer("drawer_proj_backend_aaa")
        assert result["success"] is True
        assert result.get("noop") is True


# ── KG Tools ────────────────────────────────────────────────────────────


class TestKGTools:
    def test_kg_add(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_add

        result = tool_kg_add(
            subject="Alice",
            predicate="likes",
            object="coffee",
            valid_from="2025-01-01",
        )
        assert result["success"] is True

    def test_kg_query(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_query

        result = tool_kg_query(entity="Max")
        assert result["count"] > 0

    def test_kg_invalidate(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_invalidate

        result = tool_kg_invalidate(
            subject="Max",
            predicate="does",
            object="chess",
            ended="2026-03-01",
        )
        assert result["success"] is True
        # Regression #1314: response must echo the actual ended date,
        # not silently drop it and return the literal string "today".
        assert result["ended"] == "2026-03-01"

    def test_kg_add_forwards_valid_to(self, monkeypatch, config, palace_path, kg):
        """Regression #1314 case 1: valid_to must round-trip through kg_add."""
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_add

        result = tool_kg_add(
            subject="_test_temporal",
            predicate="had_value",
            object="probe",
            valid_from="2026-01-01",
            valid_to="2026-04-28",
        )
        assert result["success"] is True

        facts = kg.query_entity("_test_temporal")
        assert len(facts) == 1
        assert facts[0]["valid_from"] == "2026-01-01"
        assert facts[0]["valid_to"] == "2026-04-28"
        # An already-ended fact must not be reported as still current.
        assert facts[0]["current"] is False

    def test_kg_add_forwards_source_provenance(self, monkeypatch, config, palace_path, kg):
        """Regression #1314 case 3: source_file / source_drawer_id reach storage."""
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace.mcp_server import tool_kg_add

        result = tool_kg_add(
            subject="operating-verb",
            predicate="candidate",
            object="husbandry",
            valid_from="2026-04-28",
            source_closet="closet-42",
            source_file="docs/decisions.md",
            source_drawer_id="drawer_abc123",
        )
        assert result["success"] is True

        triple_id = result["triple_id"]
        # Read raw row to verify all provenance columns persisted.
        with kg._lock:
            row = (
                kg._conn()
                .execute(
                    "SELECT source_closet, source_file, source_drawer_id FROM triples WHERE id = ?",
                    (triple_id,),
                )
                .fetchone()
            )
        assert row is not None
        assert row["source_closet"] == "closet-42"
        assert row["source_file"] == "docs/decisions.md"
        assert row["source_drawer_id"] == "drawer_abc123"

    def test_kg_invalidate_returns_actual_ended_date(
        self, monkeypatch, config, palace_path, seeded_kg
    ):
        """Regression #1314 case 2: response reports the resolved date, not 'today'."""
        from datetime import date as _date

        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_invalidate

        # Caller-supplied date round-trips into the response.
        explicit = tool_kg_invalidate(
            subject="Max",
            predicate="does",
            object="swimming",
            ended="2026-04-28",
        )
        assert explicit["ended"] == "2026-04-28"

        # Caller-omitted date resolves to today's ISO date — never the
        # literal string "today" the buggy implementation used to return.
        implicit = tool_kg_invalidate(
            subject="Max",
            predicate="loves",
            object="Chess",
        )
        assert implicit["ended"] != "today"
        assert implicit["ended"] == _date.today().isoformat()

    def test_kg_timeline(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_timeline

        result = tool_kg_timeline(entity="Alice")
        assert result["count"] > 0

    def test_kg_stats(self, monkeypatch, config, palace_path, seeded_kg):
        _patch_mcp_server(monkeypatch, config, seeded_kg)
        from mempalace.mcp_server import tool_kg_stats

        result = tool_kg_stats()
        assert result["entities"] >= 4


# ── Diary Tools ─────────────────────────────────────────────────────────


class TestDiaryTools:
    def test_diary_write_and_read(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        _client, _col = _get_collection(palace_path, create=True)
        del _client
        from mempalace.mcp_server import tool_diary_write, tool_diary_read

        w = tool_diary_write(
            agent_name="TestAgent",
            entry="Today we discussed authentication patterns.",
            topic="architecture",
        )
        assert w["success"] is True
        # agent_name is normalized to lowercase on write (#1243).
        assert w["agent"] == "testagent"

        r = tool_diary_read(agent_name="TestAgent")
        assert r["total"] == 1
        assert r["entries"][0]["topic"] == "architecture"
        assert "authentication" in r["entries"][0]["content"]

    def test_diary_read_empty(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        _client, _col = _get_collection(palace_path, create=True)
        del _client
        from mempalace.mcp_server import tool_diary_read

        r = tool_diary_read(agent_name="Nobody")
        assert r["entries"] == []

    def test_diary_write_same_second_shared_prefix_no_collision(
        self, monkeypatch, config, palace_path, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        _client, _col = _get_collection(palace_path, create=True)
        del _client

        from mempalace import mcp_server

        class FrozenDateTime:
            calls = [
                datetime(2026, 4, 13, 22, 15, 30, 123456),
                datetime(2026, 4, 13, 22, 15, 30, 123457),
            ]
            fallback = datetime(2026, 4, 13, 22, 15, 30, 123457)

            @classmethod
            def now(cls):
                if cls.calls:
                    return cls.calls.pop(0)
                return cls.fallback

        monkeypatch.setattr(mcp_server, "datetime", FrozenDateTime)

        from mempalace.mcp_server import tool_diary_read, tool_diary_write

        entry1 = "A" * 50 + " entry one"
        entry2 = "A" * 50 + " entry two"

        result1 = tool_diary_write(agent_name="TestAgent", entry=entry1, topic="status")
        result2 = tool_diary_write(agent_name="TestAgent", entry=entry2, topic="status")

        assert result1["success"] is True
        assert result2["success"] is True
        assert result1["entry_id"] != result2["entry_id"]

        read_result = tool_diary_read(agent_name="TestAgent")
        contents = [entry["content"] for entry in read_result["entries"]]
        assert read_result["total"] == 2
        assert entry1 in contents
        assert entry2 in contents

    def test_diary_write_source_id_is_retry_idempotent(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        _client, _col = _get_collection(palace_path, create=True)
        del _client
        from mempalace.mcp_server import tool_diary_read, tool_diary_write

        first = tool_diary_write(
            agent_name="TestAgent",
            entry="Stable diary retry content.",
            topic="status",
            source_id="session-42-summary",
        )
        second = tool_diary_write(
            agent_name="TestAgent",
            entry="Stable diary retry content.",
            topic="status",
            source_id="session-42-summary",
        )

        assert first["success"] and second["success"]
        assert first["entry_id"] == second["entry_id"]
        assert second["reason"] == "already_exists"
        assert first["receipt_id"] != second["receipt_id"]
        assert tool_diary_read(agent_name="TestAgent")["total"] == 1

    def test_diary_retry_repairs_tampered_topic(self, monkeypatch, config, palace_path, kg):
        _patch_mcp_server(monkeypatch, config, kg)
        _client, collection = _get_collection(palace_path, create=True)
        del _client
        from mempalace.mcp_server import tool_diary_write

        first = tool_diary_write(
            agent_name="TestAgent",
            entry="The topic is receipt-attested.",
            topic="original",
            source_id="topic-repair",
        )
        row = collection.get(ids=[first["entry_id"]], include=["metadatas"])
        tampered = dict(row["metadatas"][0])
        tampered["topic"] = "tampered"
        collection.update(ids=[first["entry_id"]], metadatas=[tampered])

        repaired = tool_diary_write(
            agent_name="TestAgent",
            entry="The topic is receipt-attested.",
            topic="original",
            source_id="topic-repair",
        )

        assert repaired["success"] is True
        assert repaired["reason"] == "written"
        current = collection.get(ids=[first["entry_id"]], include=["metadatas"])
        assert current["metadatas"][0]["topic"] == "original"

    def test_diary_source_id_is_scoped_by_agent_and_wing(
        self, monkeypatch, config, palace_path, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        _client, _col = _get_collection(palace_path, create=True)
        del _client
        from mempalace.mcp_server import tool_diary_write

        first = tool_diary_write(
            agent_name="AgentA",
            entry="Agent A entry.",
            wing="wing_shared",
            source_id="same-retry-id",
        )
        other_agent = tool_diary_write(
            agent_name="AgentB",
            entry="Agent B entry.",
            wing="wing_shared",
            source_id="same-retry-id",
        )
        other_wing = tool_diary_write(
            agent_name="AgentA",
            entry="Agent A in another wing.",
            wing="wing_other",
            source_id="same-retry-id",
        )

        assert first["success"] and other_agent["success"] and other_wing["success"]
        assert len({first["entry_id"], other_agent["entry_id"], other_wing["entry_id"]}) == 3

    def test_diary_read_empty_wing_spans_all_wings(self, monkeypatch, config, palace_path, kg):
        """diary_read(wing='') must return entries from every wing this agent
        wrote to. Hooks write to project-derived wings (#659); a reader that
        silos by default wing would never see those entries."""
        _patch_mcp_server(monkeypatch, config, kg)
        _client, _col = _get_collection(palace_path, create=True)
        del _client
        from mempalace.mcp_server import tool_diary_read, tool_diary_write

        w1 = tool_diary_write(
            agent_name="TestAgent",
            entry="default-wing entry",
            topic="general",
        )
        w2 = tool_diary_write(
            agent_name="TestAgent",
            entry="project-wing entry",
            topic="general",
            wing="wing_someproject",
        )
        assert w1["success"] and w2["success"]

        # Empty wing → return both entries
        r = tool_diary_read(agent_name="TestAgent", wing="")
        assert r["total"] == 2
        contents = {e["content"] for e in r["entries"]}
        assert "default-wing entry" in contents
        assert "project-wing entry" in contents

        # Explicit wing → return only that wing's entries
        r_scoped = tool_diary_read(agent_name="TestAgent", wing="wing_someproject")
        assert r_scoped["total"] == 1
        assert r_scoped["entries"][0]["content"] == "project-wing entry"

    def test_diary_read_case_insensitive_agent(self, monkeypatch, config, palace_path, kg):
        """Regression for #1243: diary_read must be case-insensitive over
        agent_name. Writing as "Claude" and reading as "claude" (or vice
        versa) must surface the same entries — sanitize_name preserved
        case, which silently dropped reads when the agent name's casing
        differed from the write."""
        _patch_mcp_server(monkeypatch, config, kg)
        _client, _col = _get_collection(palace_path, create=True)
        del _client
        from mempalace.mcp_server import tool_diary_read, tool_diary_write

        # Write as "Claude" → read as "claude" should match.
        w1 = tool_diary_write(
            agent_name="Claude",
            entry="entry written as Claude",
            topic="general",
        )
        assert w1["success"]

        r1 = tool_diary_read(agent_name="claude")
        assert "entries" in r1, r1
        contents1 = {e["content"] for e in r1["entries"]}
        assert "entry written as Claude" in contents1

        # Write as "CLAUDE" → read as "Claude" should also match the
        # same agent. After normalization both writes target the same
        # lowercase agent identity, so both entries are returned.
        w2 = tool_diary_write(
            agent_name="CLAUDE",
            entry="entry written as CLAUDE",
            topic="general",
        )
        assert w2["success"]

        r2 = tool_diary_read(agent_name="Claude")
        contents2 = {e["content"] for e in r2["entries"]}
        assert "entry written as Claude" in contents2
        assert "entry written as CLAUDE" in contents2

        # The stored agent metadata is the lowercase form, and the
        # default wing is derived from that lowercase form too.
        assert w1["agent"] == "claude"
        assert w2["agent"] == "claude"


# ── Cache Invalidation (inode/mtime) ──────────────────────────────────


class TestCacheInvalidation:
    """Tests for _get_collection inode/mtime cache invalidation logic."""

    def test_mtime_change_invalidates_cache(self, monkeypatch, config, palace_path, kg):
        """When mtime changes, the cached collection should be replaced."""
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        # Create a real collection so _get_collection succeeds
        _client, _col = _get_collection(palace_path, create=True)
        del _client

        # Prime the cache
        col1 = mcp_server._get_collection()
        assert col1 is not None

        # Simulate an external write changing the mtime
        old_mtime = mcp_server._palace_db_mtime
        monkeypatch.setattr(mcp_server, "_palace_db_mtime", old_mtime - 10.0)

        # _get_collection should detect the mtime drift and reconnect
        col2 = mcp_server._get_collection()
        assert col2 is not None

    def test_inode_change_invalidates_cache(self, monkeypatch, config, palace_path, kg):
        """When inode changes (file replaced), the cached collection should be replaced."""
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        _client, _col = _get_collection(palace_path, create=True)
        del _client

        # Prime the cache
        col1 = mcp_server._get_collection()
        assert col1 is not None

        # Simulate a rebuild that changes the inode
        monkeypatch.setattr(mcp_server, "_palace_db_inode", 99999)

        col2 = mcp_server._get_collection()
        assert col2 is not None

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="Windows holds chroma.sqlite3 open while the client is cached, blocking os.remove",
    )
    def test_missing_db_invalidates_cache(self, monkeypatch, config, palace_path, kg):
        """When chroma.sqlite3 disappears, a cached collection should be invalidated."""
        _patch_mcp_server(monkeypatch, config, kg)
        import os
        from mempalace import mcp_server

        _client, _col = _get_collection(palace_path, create=True)
        del _client

        # Prime the cache
        col1 = mcp_server._get_collection()
        assert col1 is not None
        assert mcp_server._collection_cache is not None

        # Delete the DB file to simulate a rebuild in progress
        db_file = os.path.join(palace_path, "chroma.sqlite3")
        if os.path.isfile(db_file):
            os.remove(db_file)

        # Cache should be invalidated; _get_collection returns None
        # because the backend can't open a missing DB without create=True
        mcp_server._get_collection()
        # The key assertion: the old cached collection was dropped
        assert mcp_server._palace_db_inode == 0
        assert mcp_server._palace_db_mtime == 0.0

    def test_reconnect_reports_failure_when_no_palace(self, monkeypatch, config, kg):
        """tool_reconnect should report failure when no collection is available."""
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        # Make _get_collection always return None
        monkeypatch.setattr(
            mcp_server,
            "_get_collection",
            lambda create=False, with_embedding=True: None,
        )

        result = mcp_server.tool_reconnect()
        assert result["success"] is False
        assert "No palace found" in result["message"]
        assert result["drawers"] == 0

    def test_reconnect_reports_success(self, monkeypatch, config, palace_path, kg):
        """tool_reconnect should report success with drawer count."""
        _patch_mcp_server(monkeypatch, config, kg)
        _client, _col = _get_collection(palace_path, create=True)
        del _client
        from mempalace import mcp_server

        result = mcp_server.tool_reconnect()
        assert result["success"] is True
        assert "Reconnected" in result["message"]
        assert isinstance(result["drawers"], int)

    def test_get_collection_create_true_avoids_get_or_create_on_reopen(
        self, monkeypatch, config, palace_path, kg
    ):
        """Regression for the MCP-server half of #1262.

        ChromaDB 1.5.x's Rust bindings SIGSEGV when
        ``client.get_or_create_collection`` is called with metadata that
        differs from the collection's stored metadata. The Stop hook
        path (``tool_diary_write`` -> ``_get_collection(create=True)``)
        was reaching that codepath on every session-end; #1262 fixed
        the equivalent crash class in ``ChromaBackend`` but left this
        site untouched. ``_get_collection(create=True)`` must call
        ``client.get_collection`` first and only fall back to
        ``client.create_collection`` when the collection does not yet
        exist on disk.
        """
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        col1 = mcp_server._get_collection(create=True)
        assert col1 is not None

        client = mcp_server._client_cache
        assert client is not None

        # Patch at the class level — chromadb's mtime-change detection
        # may rebuild the client between calls, so an instance-level
        # spy would not survive.
        client_cls = type(client)
        calls: list[tuple] = []

        def _spy(self, *args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError(
                "get_or_create_collection must not be called on reopen "
                "(SIGSEGV path on metadata mismatch)"
            )

        monkeypatch.setattr(client_cls, "get_or_create_collection", _spy)
        mcp_server._collection_cache = None

        col2 = mcp_server._get_collection(create=True)
        assert col2 is not None
        assert calls == [], f"get_or_create_collection was called: {calls}"

    def test_read_collection_cache_miss_does_not_pin_or_create(
        self, monkeypatch, config, palace_path, kg
    ):
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        created = mcp_server._get_collection(create=True)
        assert created is not None
        client_cls = type(mcp_server._client_cache)
        real_get = client_cls.get_collection
        create_calls = []

        def get_existing(self, name, **kwargs):
            return real_get(self, name, **kwargs)

        def fail_create(self, *args, **kwargs):
            create_calls.append((args, kwargs))
            raise AssertionError("read-only collection access must not create")

        monkeypatch.setattr(client_cls, "get_collection", get_existing)
        monkeypatch.setattr(client_cls, "create_collection", fail_create)
        monkeypatch.setattr(
            mcp_server,
            "_pin_hnsw_threads",
            lambda *_args, **_kwargs: pytest.fail("read-only collection access must not modify"),
        )
        mcp_server._collection_cache = None

        reopened = mcp_server._get_collection(create=False)

        assert reopened is not None
        assert create_calls == []

    def test_get_collection_passes_embedding_function(self, monkeypatch, config, palace_path, kg):
        """Regression for #1299.

        ``mcp_server._get_collection`` must pass ``embedding_function=`` into
        both ``client.get_collection`` and ``client.create_collection``,
        mirroring ``ChromaBackend.get_collection``. Without it, ChromaDB 1.x
        falls back to its built-in ``DefaultEmbeddingFunction`` (whose lazy
        ONNX provider selection has SIGSEGV'd on python 3.14 + Apple Silicon),
        and writers/readers can disagree with the miner about which EF is
        bound to the collection. The miner / Stop hook ingest path routes
        through ``ChromaBackend.get_collection`` which does this correctly;
        the MCP server must match.
        """
        _patch_mcp_server(monkeypatch, config, kg)
        from mempalace import mcp_server

        client = mcp_server._get_client()
        client_cls = type(client)
        captured: dict[str, list[dict]] = {"get": [], "create": []}
        real_get = client_cls.get_collection
        real_create = client_cls.create_collection

        def _spy_get(self, name, **kwargs):
            captured["get"].append(dict(kwargs))
            return real_get(self, name, **kwargs)

        def _spy_create(self, name, **kwargs):
            captured["create"].append(dict(kwargs))
            return real_create(self, name, **kwargs)

        monkeypatch.setattr(client_cls, "get_collection", _spy_get)
        monkeypatch.setattr(client_cls, "create_collection", _spy_create)
        mcp_server._collection_cache = None

        col = mcp_server._get_collection(create=True)
        assert col is not None

        all_calls = captured["get"] + captured["create"]
        assert all_calls, "expected get_collection or create_collection to be called"
        for kwargs in all_calls:
            assert "embedding_function" in kwargs, (
                f"missing embedding_function= in chromadb call: {kwargs}"
            )
            assert kwargs["embedding_function"] is not None

        # Same expectation on the create=False (cache-miss) reopen path.
        mcp_server._collection_cache = None
        captured["get"].clear()
        captured["create"].clear()
        col2 = mcp_server._get_collection()
        assert col2 is not None
        assert captured["get"], "expected get_collection on cache-miss reopen"
        for kwargs in captured["get"]:
            assert "embedding_function" in kwargs
            assert kwargs["embedding_function"] is not None


# ── Replacement directory at the palace path ───────────────────────────

# Both tests rename the palace directory while a live Chroma client still holds its
# SQLite database open. Windows refuses to rename a directory that has open files in it
# (WinError 5), so a palace cannot be replaced underneath an open client there and the
# stale-client case these tests cover does not arise on that platform.
_REPLACED_UNDER_AN_OPEN_CLIENT = pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows cannot rename a directory whose files are open, so a palace cannot "
    "be replaced underneath a live Chroma client there",
)


@_REPLACED_UNDER_AN_OPEN_CLIENT
def test_mcp_releases_its_cached_client_to_open_a_replacement_directory(
    monkeypatch, config, palace_path, kg
):
    """A healthy replacement at the same path opens once MCP gives back its old client."""
    from chromadb.api.shared_system_client import SharedSystemClient

    from mempalace import mcp_server
    from mempalace.backends import chroma as chroma_module
    from mempalace.palace_identity import capture_palace_identity

    _patch_mcp_server(monkeypatch, config, kg)
    old = mcp_server._get_collection(create=True)
    assert old is not None
    live_path = capture_palace_identity(palace_path).path
    old_system = SharedSystemClient._identifier_to_system[live_path]

    os.rename(palace_path, palace_path + ".retired")  # directory B takes A's place
    os.makedirs(palace_path)

    replacement = mcp_server._get_collection(create=True)

    assert replacement is not None
    new_system = SharedSystemClient._identifier_to_system[live_path]
    assert new_system is not old_system
    recorded_key, recorded_system = chroma_module._PATH_BOUND_KEYS[live_path]
    assert recorded_system is new_system
    assert recorded_key == capture_palace_identity(palace_path).key


@_REPLACED_UNDER_AN_OPEN_CLIENT
def test_mcp_reprobes_capacity_for_the_replacement_it_retries_to_open(
    monkeypatch, config, palace_path, kg
):
    """The retry after releasing the old client is gated by a fresh capacity verdict."""
    from mempalace import mcp_server

    _patch_mcp_server(monkeypatch, config, kg)
    assert mcp_server._get_collection(create=True) is not None
    os.rename(palace_path, palace_path + ".retired")
    os.makedirs(palace_path)

    probes = []

    def probe(**_kwargs):
        probes.append(len(probes))
        # The first verdict is healthy; the one for the instance actually retried is not.
        monkeypatch.setattr(mcp_server, "_vector_disabled", len(probes) > 1)
        monkeypatch.setattr(mcp_server, "_vector_disabled_reason", "replacement unproven")

    built = []
    real_make = ChromaBackend.make_client
    monkeypatch.setattr(mcp_server, "_refresh_vector_disabled_flag", probe)
    monkeypatch.setattr(
        ChromaBackend,
        "make_client",
        staticmethod(lambda path: built.append(path) or real_make(path)),
    )

    with pytest.raises(RuntimeError, match="replacement unproven"):
        mcp_server._get_client()
    assert len(probes) == 2
    assert len(built) == 1  # only the refused first attempt; the retry never opened


@_REPLACED_UNDER_AN_OPEN_CLIENT
def test_mcp_replacement_stays_refused_while_another_owner_holds_the_old_system(
    monkeypatch, config, palace_path, kg
):
    from mempalace import mcp_server
    from mempalace.palace_identity import PalaceIdentityError

    _patch_mcp_server(monkeypatch, config, kg)
    assert mcp_server._get_collection(create=True) is not None
    other_owner = ChromaBackend.make_client(palace_path)  # a second handle, not MCP's
    try:
        os.rename(palace_path, palace_path + ".retired")
        os.makedirs(palace_path)
        with pytest.raises(PalaceIdentityError, match="held open"):
            mcp_server._get_client()
    finally:
        ChromaBackend._close_client(other_owner)


def test_reconnect_gives_back_the_cached_client(monkeypatch, config, palace_path, kg):
    from mempalace import mcp_server

    _patch_mcp_server(monkeypatch, config, kg)
    assert mcp_server._get_collection(create=True) is not None
    cached = mcp_server._client_cache
    released = []
    real_release = ChromaBackend._release_superseded_client
    monkeypatch.setattr(
        ChromaBackend,
        "_release_superseded_client",
        staticmethod(lambda client: released.append(client) or real_release(client)),
    )

    result = mcp_server.tool_reconnect()

    assert result["success"] is True
    assert released and released[0] is cached
    assert mcp_server._client_cache is not cached


@_REPLACED_UNDER_AN_OPEN_CLIENT
def test_mcp_write_scope_on_the_old_palace_refuses_the_replacement_retry(
    monkeypatch, config, palace_path, kg
):
    """A write request locked on the old directory must not open its replacement."""
    from mempalace import mcp_server
    from mempalace.palace import mine_palace_lock
    from mempalace.write_receipts import managed_write_scope

    _patch_mcp_server(monkeypatch, config, kg)
    assert mcp_server._get_collection(create=True) is not None
    cached = mcp_server._client_cache
    built, released = [], []
    real_make = ChromaBackend.make_client
    monkeypatch.setattr(
        ChromaBackend,
        "make_client",
        staticmethod(lambda path: built.append(path) or real_make(path)),
    )
    real_release = ChromaBackend._release_superseded_client
    monkeypatch.setattr(
        ChromaBackend,
        "_release_superseded_client",
        staticmethod(lambda client: released.append(client) or real_release(client)),
    )

    with managed_write_scope(palace_path, lock_factory=mine_palace_lock):
        os.rename(palace_path, palace_path + ".retired")
        os.makedirs(palace_path)
        before = sorted(os.listdir(palace_path))
        assert mcp_server._get_collection(create=True) is None

    assert len(built) == 1  # only the refused first attempt; no retry on the replacement
    assert [client for client in released if client is not None] == []  # kept under the lock
    assert sorted(os.listdir(palace_path)) == before  # nothing created in the replacement
    assert mcp_server._superseded_client is cached  # kept for the next open to give back

    # Outside the write scope the handoff proceeds: the old client is given back first.
    assert mcp_server._get_collection(create=True) is not None
    assert cached in released
    assert mcp_server._superseded_client is None
    assert mcp_server._client_cache is not cached


@_REPLACED_UNDER_AN_OPEN_CLIENT
def test_mcp_write_scope_on_the_replacement_still_retries_the_open(
    monkeypatch, config, palace_path, kg
):
    from mempalace import mcp_server
    from mempalace.palace import mine_palace_lock
    from mempalace.write_receipts import managed_write_scope

    _patch_mcp_server(monkeypatch, config, kg)
    assert mcp_server._get_collection(create=True) is not None
    old = mcp_server._client_cache
    os.rename(palace_path, palace_path + ".retired")
    os.makedirs(palace_path)

    with managed_write_scope(palace_path, lock_factory=mine_palace_lock):
        assert mcp_server._get_collection(create=True) is not None

    assert mcp_server._client_cache is not old
