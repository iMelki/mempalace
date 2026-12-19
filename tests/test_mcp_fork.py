"""
test_mcp_fork.py — fork-only MCP server tests (#51 capacity probe, receipt-managed writes).

Upstream split its MCP tests into tests/mcp/; these are the tests the fork
added on top of the old single-file suite, kept together so the merge stays
auditable.

Tests each tool handler directly (unit-level) and the handle_request
dispatch layer (integration-level). Uses isolated palace + KG fixtures
via monkeypatch to avoid touching real data.
"""

import threading
import time
from pathlib import Path

import pytest
from _mcp_server_helpers import _patch_mcp_server as _shared_patch_mcp_server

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
    """Upstream's shared patch, plus a fresh capacity-probe cache per test."""
    from mempalace import mcp_server

    _shared_patch_mcp_server(monkeypatch, config, kg)
    mcp_server._invalidate_hnsw_capacity_probe_cache()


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

        # The merge keeps upstream's unmanaged writes for calls without a
        # source_id; the receipt-managed path (and its lock) is opted into by
        # passing one.
        result = mcp_server.tool_update_drawer(
            "noop", content=None, wing=None, room=None, source_id="noop-source"
        )

        assert result == {"success": True, "drawer_id": "noop", "noop": True}
        assert captured == {
            "palace_path": config.palace_path,
            "lock_factory": mcp_server.mine_palace_lock,
        }

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "Owner decision pending: the merge keeps upstream's unmanaged MCP writes when "
            "no source_id is given (hybrid); the fork required source_id on every mutation."
        ),
    )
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

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "Owner decision pending: the merge keeps upstream's unmanaged MCP writes when "
            "no source_id is given (hybrid); the fork required source_id on every mutation."
        ),
    )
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


class TestDiaryTools:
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


class TestCacheInvalidation:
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
