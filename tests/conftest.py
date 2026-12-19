"""
conftest.py — Shared fixtures for MemPalace tests.

Provides isolated palace and knowledge graph instances so tests never
touch the user's real data or leak temp files on failure.

HOME is redirected to a temp directory at module load time — before any
mempalace imports — so that module-level initialisations (e.g.
``_kg = KnowledgeGraph()`` in mcp_server) write to a throwaway location
instead of the real user profile.
"""

import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import time

# ── Isolate HOME before any mempalace imports ──────────────────────────
_original_env = {}
_session_tmp = tempfile.mkdtemp(prefix="mempalace_session_")

for _var in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"):
    _original_env[_var] = os.environ.get(_var)

os.environ["HOME"] = _session_tmp
os.environ["USERPROFILE"] = _session_tmp
os.environ["HOMEDRIVE"] = os.path.splitdrive(_session_tmp)[0] or "C:"
os.environ["HOMEPATH"] = os.path.splitdrive(_session_tmp)[1] or _session_tmp

# ── Drop the developer's own MemPalace settings for the session ─────────
# Isolating HOME is not enough on a machine that configures MemPalace through
# the environment. A contributor who exports MEMPALACE_BACKEND=pgvector and
# MEMPALACE_PGVECTOR_DSN (the documented way to attach a shared backend) hands
# those to every test, and tests that spawn a subprocess pass them on. Two
# things then go wrong:
#
#   * Tests that build a palace in tmp_path select the ambient backend instead
#     of the local default, and fail as BackendMismatchError once the on-disk
#     artifacts disagree with the selected backend.
#   * A test that redirects HOME and then runs a hook writes to the configured
#     remote database. The palace path under the temp HOME hashes to a new
#     table prefix, so the write lands in its own tables rather than the
#     contributor's real ones — observed on a shared pgvector instance, where
#     two `tests/test_antigravity_hooks_shell.py` cases left stray tables
#     behind in the production database.
#
# CI sets none of these, so clearing them is what makes a local run reproduce
# CI rather than the developer's own configuration. Values are captured for
# the restore in ``_isolate_home`` and only ambient ones are removed: a test
# that sets MEMPALACE_* through monkeypatch or an explicit subprocess env is
# unaffected, because that happens after this module is imported.
_PRESERVE_TEST_ENV = {
    # Fork native-lifecycle harness (#50): the pre-push caller passes these to
    # the pytest process itself.
    "MEMPALACE_BOUND_NATIVE_LIFECYCLE",
    "MEMPALACE_TEST_LIFECYCLE_RECEIPT",
    "MEMPALACE_DOCS_GA_ID",
    "MEMPALACE_PGVECTOR_LIVE_DSN",
    "MEMPALACE_PGVECTOR_LIVE_URL",
    "MEMPALACE_QDRANT_LIVE_API_KEY",
    "MEMPALACE_QDRANT_LIVE_URL",
    "MEMPALACE_REQUIRE_NATIVE",
    "MEMPALACE_RUN_EG2_AUDIO",
    "MEMPALACE_RUN_EG2_IMAGE",
    "MEMPALACE_TEST_EMBEDDINGGEMMA_ONNX",
}
for _var in [
    _k
    for _k in os.environ
    if _k.startswith(("MEMPALACE_", "MEMPAL_")) and _k not in _PRESERVE_TEST_ENV
]:
    _original_env[_var] = os.environ.pop(_var)

# mempalace#41: give the managed-write readback loops (write_receipts.py) a
# generous budget under test rather than the 5s production default, so a
# loaded full-suite run has more headroom before the bounded retry gives up.
# `setdefault` so a developer's own override (e.g. to force 0.0 and exercise
# the deadline path outside `monkeypatch`) still wins. Individual tests that
# `monkeypatch.setattr` the module constant directly take precedence over
# both, since that assignment happens after import time.
os.environ.setdefault("MEMPALACE_MANAGED_WRITE_READBACK_TIMEOUT_SECONDS", "20")

# mempalace#50: bound OpenMP/OpenBLAS/ONNX/Rayon pools BEFORE chromadb
# imports those native libraries. Later setdefault calls are no-ops.
from mempalace.native_lifecycle import (  # noqa: E402
    NativeLifecycleMonitor,
    apply_native_thread_bounds,
    bound_native_lifecycle_enabled,
    close_chroma_client,
    install_persistent_client_tracker,
    release_native_sessions,
)

apply_native_thread_bounds()

# Now it is safe to import mempalace modules that trigger initialisation.
import pytest  # noqa: E402

from mempalace.backends.chroma import ChromaBackend  # noqa: E402
from mempalace.config import MempalaceConfig  # noqa: E402
from mempalace.knowledge_graph import KnowledgeGraph  # noqa: E402

if bound_native_lifecycle_enabled():
    install_persistent_client_tracker()

_NATIVE_LIFECYCLE_MONITOR = NativeLifecycleMonitor()


_TEST_EMBED_DIM = 384
_TEST_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_REAL_EMBEDDING_TEST_MODULES = {
    "test_embedding",
    "test_embedding_api",
    "test_embeddinggemma",
    "test_embeddinggemma2",
    "test_embeddinggemma2_device",
    "test_embeddinggemma2_integration",
    "test_embedding_model_fallback",
}


def _stable_test_embedding(text: str) -> list[float]:
    """Small deterministic embedding for tests that do not test ONNX itself."""
    vec = [0.0] * _TEST_EMBED_DIM
    tokens = _TEST_TOKEN_RE.findall((text or "").lower())
    if not tokens:
        tokens = [""]
    for token in tokens:
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        vec[int.from_bytes(digest[:4], "little") % _TEST_EMBED_DIM] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class _StableTestEmbeddingFunction:
    @staticmethod
    def name() -> str:
        return "default"

    @staticmethod
    def build_from_config(config):
        _StableTestEmbeddingFunction.validate_config(config)
        return _StableTestEmbeddingFunction()

    @staticmethod
    def validate_config(config) -> None:
        return

    def get_config(self) -> dict:
        return {}

    def is_legacy(self) -> bool:
        return False

    def default_space(self) -> str:
        return "cosine"

    def supported_spaces(self) -> list[str]:
        return ["cosine", "l2", "ip"]

    def embed_query(self, input):
        return self(input=input)

    def __call__(self, input):
        return [_stable_test_embedding(str(text)) for text in list(input or [])]


# One deterministic embedding function for the whole suite (the fork's own
# fixtures and upstream's autouse patch share it, so a palace written through
# one path is queried with the same vectors through any other).
_TEST_EMBEDDING_FUNCTION = _StableTestEmbeddingFunction()


# Redirect ChromaDB's ONNX model cache back to the real user's cache so tests
# don't re-download the 79 MB model on every run. The HOME redirect above
# would otherwise point ONNXMiniLM_L6_V2.DOWNLOAD_PATH at the empty temp dir.
try:
    from pathlib import Path

    from chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 import (
        ONNXMiniLM_L6_V2,
    )

    _real_home = _original_env.get("USERPROFILE") or _original_env.get("HOME")
    if _real_home:
        _real_cache = Path(_real_home) / ".cache" / "chroma" / "onnx_models" / "all-MiniLM-L6-v2"
        if _real_cache.exists():
            ONNXMiniLM_L6_V2.DOWNLOAD_PATH = _real_cache
except ImportError:
    pass


# Upstream modules that drive the MCP tools over freshly mined test palaces.
# The fork's HNSW capacity probe (#51) fails closed on a palace it cannot prove
# healthy, which includes a fresh palace whose segment metadata has not been
# flushed yet, so these modules run with a proven-healthy probe. The probe
# itself is covered by the tests that patch it explicitly (tests/test_mcp_fork.py,
# tests/test_hnsw_capacity.py, tests/test_vector_write_gate.py).
_HEALTHY_HNSW_PROBE_TEST_MODULES = {
    "test_aaak_collection",
    "test_bookkeeping_rows",
    "test_bulk_drawer_tools",
    "test_clean_lone_surrogates",
    "test_diary_sqlite_reads",
    "test_diary_write_path",
    "test_drawer_sqlite_reads",
    "test_drawers_removed",
    "test_embedding_model_fallback",
    "test_hermes_integration",
    "test_hooks_cli",
    "test_hub_reconnect_during_mine",
    "test_mcp_light_server",
    "test_revision_write_failures",
    "test_stray_byte_consumers",
    "test_timeutil",
}


def healthy_disposable_hnsw_probe(monkeypatch):
    """Report a healthy HNSW capacity for the disposable test palaces."""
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


@pytest.fixture(autouse=True)
def _healthy_hnsw_probe_for_listed_modules(request, monkeypatch):
    module_name = getattr(getattr(request, "module", None), "__name__", "")
    if module_name.rsplit(".", 1)[-1] not in _HEALTHY_HNSW_PROBE_TEST_MODULES:
        yield
        return
    healthy_disposable_hnsw_probe(monkeypatch)
    yield
    from mempalace import mcp_server

    mcp_server._invalidate_hnsw_capacity_probe_cache()


@pytest.fixture(autouse=True)
def _stable_embedding_function_for_tests(request, monkeypatch):
    """Keep ordinary tests off ChromaDB's native ONNX embedding path.

    Module-sized Windows runs were crashing inside onnxruntime after many raw
    Chroma add/query calls. The embedding-specific tests opt out below; every
    other test gets a deterministic in-process EF so it still exercises vector
    writes/search without loading native ONNX sessions.
    """
    module_name = getattr(getattr(request, "module", None), "__name__", "")
    if module_name in _REAL_EMBEDDING_TEST_MODULES:
        yield
        return

    ef = _TEST_EMBEDDING_FUNCTION

    from chromadb.api.types import DefaultEmbeddingFunction

    import mempalace.backends.chroma as chroma_mod
    import mempalace.backends.embedding_wrapper as embedding_wrapper
    import mempalace.embedding as embedding_mod

    monkeypatch.setattr(DefaultEmbeddingFunction, "__call__", lambda self, input: ef(input=input))
    monkeypatch.setattr(
        DefaultEmbeddingFunction, "embed_query", lambda self, input: ef(input=input)
    )
    monkeypatch.setattr(embedding_mod, "get_embedding_function", lambda *_, **__: ef)
    monkeypatch.setattr(
        chroma_mod.ChromaBackend, "_resolve_embedding_function", staticmethod(lambda **_: ef)
    )
    monkeypatch.setattr(embedding_wrapper, "_embed_texts", lambda texts, **_: ef(input=list(texts)))
    yield


def _reset_loaded_mcp_writer_state(mcp_server) -> None:
    """Release process-global MCP writer state between tests.

    The atexit-registration flag is deliberately preserved. Its callback is
    registered for the lifetime of the Python process, so resetting the flag
    would allow later writer acquisitions to register duplicate callbacks.
    """
    release_writer_lock = getattr(
        mcp_server,
        "_release_mcp_writer_lock",
        None,
    )
    try:
        if callable(release_writer_lock):
            release_writer_lock()
    finally:
        # Normalize status even when the prior test left a failed/read-only
        # attempt rather than an acquired context manager.
        for name, value in (
            ("_MCP_WRITER_LOCK_CM", None),
            ("_MCP_WRITER_READ_ONLY", False),
            ("_MCP_WRITER_LOCK_FAILED", False),
            ("_MCP_WRITER_LOCK_ERROR", ""),
        ):
            if hasattr(mcp_server, name):
                setattr(mcp_server, name, value)


@pytest.fixture(autouse=True)
def _no_dns_lookups(request, monkeypatch):
    """Keep the suite off the resolver.

    ``llm_client.endpoint_is_local`` resolves a single-label host (``gpu-box``),
    a ``.local`` name or ``host.docker.internal`` through ``getaddrinfo`` to
    decide whether an endpoint is on the user's network, and every
    ``OpenAICompatEmbeddingFunction`` construction runs that check. A failed
    lookup of a placeholder such as ``http://h`` costs about 2.7 s on Windows
    (milliseconds on Linux), which put several minutes of DNS timeouts into
    the Windows CI run, and a real name makes the suite depend on outbound
    DNS from the runner.

    Tests use literal addresses (``127.0.0.1``) or dotted names, which never
    resolve. One that must drive the resolver itself opts out with
    ``@pytest.mark.resolves_dns`` and stubs ``socket.getaddrinfo``.
    """
    if request.node.get_closest_marker("resolves_dns"):
        yield
        return
    import mempalace.llm_client as llm_client

    def _refuse(host):
        raise AssertionError(
            f"test asked DNS to resolve {host!r}; use a literal address such as "
            "127.0.0.1 (or a dotted name, which is judged external without a "
            "lookup), or mark the test @pytest.mark.resolves_dns"
        )

    monkeypatch.setattr(llm_client, "_resolves_private", _refuse)
    yield


def _server_bind_without_reverse_dns(self):
    import socketserver

    socketserver.TCPServer.server_bind(self)
    host, port = self.server_address[:2]
    self.server_name = host
    self.server_port = port


@pytest.fixture(autouse=True, scope="session")
def _no_reverse_dns_on_http_server_bind():
    """Bind test HTTP servers without resolving the address back to a name.

    ``http.server.HTTPServer.server_bind`` sets ``server_name`` through
    ``socket.getfqdn(host)``, a reverse lookup of the bind address. On a
    runner whose resolver has no answer for loopback, that lookup waits out
    the resolver's timeout: the first server each xdist worker started on the
    hosted macOS runner took 35 s to bind. Nothing reads the name (only CGI
    handling does), so bind as ``TCPServer`` does and keep the literal host,
    the way ``mempalace.daemon`` already does for its own server.
    Session-scoped so module-scoped server fixtures are covered too.
    """
    import http.server

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(http.server.HTTPServer, "server_bind", _server_bind_without_reverse_dns)
        yield


@pytest.fixture(autouse=True)
def _release_palace_anchors():
    """Close anchor connections on ``chroma.sqlite3`` after each test.

    On Linux mempalace keeps one idle connection per database inode for the life
    of the process; across thousands of temporary palaces that would run the
    test process out of descriptors. Only acts when the module is loaded.
    """
    yield
    import sys

    inproc = sys.modules.get("mempalace.backends._inproc_sqlite")
    if inproc is not None:
        inproc.release_all()


def _realign_default_backend(palace_module):
    """Make ``palace._DEFAULT_BACKEND`` the registry's chroma instance again.

    In production the two are the same object. ``reset_backends()`` (called by
    several test modules) closes that instance and empties the registry, so the
    next ``get_backend("chroma")`` builds a second one while ``_DEFAULT_BACKEND``
    keeps pointing at the closed original. Later tests then patch one object
    and the code under test uses the other.
    """
    from mempalace.backends import registry
    from mempalace.backends.chroma import ChromaBackend

    current = registry.get_backend("chroma")
    if isinstance(current, ChromaBackend) and current is not palace_module._DEFAULT_BACKEND:
        palace_module._DEFAULT_BACKEND = current


@pytest.fixture(autouse=True)
def _fresh_one_shot_warnings():
    """Let every test see the warnings that fire once per process."""
    from mempalace import _once

    _once.reset()


@pytest.fixture(autouse=True)
def _utc_local_zone(monkeypatch):
    """Read naive legacy timestamps as UTC so results don't depend on the host zone.

    Tests that need another zone set ``timeutil._LOCAL_TZ`` themselves.
    """
    from datetime import timezone

    from mempalace import timeutil

    monkeypatch.setattr(timeutil, "_LOCAL_TZ", timezone.utc)


def _release_native_or_default_backend() -> None:
    if bound_native_lifecycle_enabled():
        # Close tracked PersistentClients, the default backend cache,
        # an already-imported MCP client cache, and ONNX EF sessions
        # before dropping Python references (mempalace#50).
        release_native_sessions()
        return
    try:
        from mempalace import palace

        palace.reset_default_backend()
    except (ImportError, AttributeError):
        pass


@pytest.fixture(autouse=True)
def _reset_mcp_cache(monkeypatch):
    """Reset cached MCP state between tests without importing mcp_server.

    If mempalace.mcp_server is already imported, release its writer lease,
    reset writer-status globals, and close/clear its KG and storage caches. If
    it has not been imported, leave it unloaded so fork/spawn-based tests do
    not inherit extra Chroma/SQLite state.

    ``monkeypatch`` is an intentional ordering dependency. This fixture must
    tear down before monkeypatch restores module globals; otherwise a writer
    context acquired after a test patches ``_MCP_WRITER_LOCK_CM`` can be
    discarded without its ``__exit__`` method running.

    Fork notes (mempalace#41/#50): also resets ``palace._DEFAULT_BACKEND`` and
    ``miner._ENTITY_REGISTRY_CACHE`` and, with bounded native lifecycle, closes
    tracked native sessions through their supported APIs.
    """
    del monkeypatch

    def _clear_cache():
        try:
            import sys

            mcp_server = sys.modules.get("mempalace.mcp_server")
            if mcp_server is not None:
                stop_sync = getattr(mcp_server, "_stop_peer_sync_thread", None)
                if callable(stop_sync):
                    try:
                        stop_sync()
                    except Exception:
                        pass

                _reset_loaded_mcp_writer_state(mcp_server)
                for kg in list(getattr(mcp_server, "_kg_by_path", {}).values()):
                    close = getattr(kg, "close", None)
                    if close is not None:
                        try:
                            close()
                        except Exception:
                            pass

                if hasattr(mcp_server, "_kg_by_path"):
                    mcp_server._kg_by_path.clear()

                for ls in list(getattr(mcp_server, "_logstream_by_path", {}).values()):
                    close = getattr(ls, "close", None)
                    if close is not None:
                        try:
                            close()
                        except Exception:
                            pass

                if hasattr(mcp_server, "_logstream_by_path"):
                    mcp_server._logstream_by_path.clear()

                # Close (not just dereference) the cached chromadb client so its
                # rust-side file handles are released; on Windows a bare deref
                # leaves them locked and leaks across the session (#1128).
                cached_client = getattr(mcp_server, "_client_cache", None)
                if cached_client is not None:
                    close = getattr(cached_client, "close", None)
                    if callable(close):
                        try:
                            close()
                        except Exception:
                            pass
                mcp_server._client_cache = None
                mcp_server._collection_cache = None
                if hasattr(mcp_server, "_collection_cache_backend"):
                    mcp_server._collection_cache_backend = None
                if hasattr(mcp_server, "_collection_cache_palace"):
                    mcp_server._collection_cache_palace = None
                if hasattr(mcp_server, "_collection_open_error"):
                    mcp_server._collection_open_error = None
        except AttributeError:
            pass
        _release_native_or_default_backend()
        try:
            # Reset the per-process quarantine gate so tests don't leak
            # state through ChromaBackend._quarantined_paths, and drop cached
            # HNSW capacity verdicts (#1471) for the same reason — a test that
            # reuses a palace path would otherwise inherit the previous test's
            # verdict.
            from mempalace.backends.chroma import ChromaBackend, reset_hnsw_capacity_cache

            ChromaBackend._quarantined_paths.clear()
            reset_hnsw_capacity_cache()
        except (ImportError, AttributeError):
            pass

        from mempalace import search_util

        search_util._known_wings_cache.clear()

        # Release chromadb clients opened through the backend layer. Many tests
        # reach the store via palace.get_collection() (sweep, repair, CLI, ...),
        # which caches one PersistentClient per palace_path on the long-lived
        # backend singleton and never closes it. chromadb frees the rust-side
        # SQLite/HNSW file handles only on client.close(); on POSIX the open
        # handles are harmless, but on Windows they stay locked and accumulate
        # across the session until a later test's HNSW segment write fails
        # (#1128 Windows CI). close_palace() closes the client and drops the
        # handle without marking the backend closed, so it stays reusable.
        try:
            from mempalace import palace as _palace

            _realign_default_backend(_palace)
            backend = getattr(_palace, "_DEFAULT_BACKEND", None)
            # The fork keys the client cache on palace identity, not path, so
            # drop every client through reset() (keeps the backend reusable).
            reset = getattr(backend, "reset", None)
            if callable(reset):
                try:
                    reset()
                except Exception:
                    pass
        except (ImportError, AttributeError):
            pass
        try:
            from mempalace import miner

            miner.reset_entity_registry_cache()
        except (ImportError, AttributeError):
            pass

    _clear_cache()
    yield
    _clear_cache()


@pytest.fixture(autouse=True)
def _force_test_embedding_function(request, monkeypatch):
    # Embedding-specific modules test the real resolver (upstream opt-out).
    module_name = getattr(getattr(request, "module", None), "__name__", "")
    if module_name in _REAL_EMBEDDING_TEST_MODULES:
        return
    from mempalace.backends.chroma import ChromaBackend

    monkeypatch.setattr(
        ChromaBackend,
        "_resolve_embedding_function",
        staticmethod(lambda **_: _TEST_EMBEDDING_FUNCTION),
    )


@pytest.fixture
def test_embedding_function():
    return _TEST_EMBEDDING_FUNCTION


@pytest.fixture(scope="session", autouse=True)
def _isolate_home():
    """Ensure HOME points to a temp dir for the entire test session.

    The env vars were already set at module level (above) so that
    module-level initialisations are captured.  This fixture simply
    restores the originals on teardown and cleans up the temp dir.
    """
    yield
    for var, orig in _original_env.items():
        if orig is None:
            os.environ.pop(var, None)
        else:
            os.environ[var] = orig
    shutil.rmtree(_session_tmp, ignore_errors=True)


@pytest.fixture
def tokenless_http_hub(monkeypatch):
    """Serve MCP HTTP without a bearer token, as ``mempalace serve --no-token`` does.

    The transport requires a token by default; suites that drive a loopback
    hub with raw HTTP requests opt out with this rather than carry a token.
    """
    monkeypatch.delenv("MEMPALACE_MCP_HTTP_TOKEN", raising=False)
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN", "1")


@pytest.fixture
def tmp_dir():
    """Create and auto-cleanup a temporary directory."""
    d = tempfile.mkdtemp(prefix="mempalace_test_")
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def palace_path(tmp_dir):
    """Path to an empty palace directory inside tmp_dir."""
    p = os.path.join(tmp_dir, "palace")
    os.makedirs(p)
    return p


@pytest.fixture
def config(tmp_dir, palace_path):
    """A MempalaceConfig pointing at the temp palace."""
    cfg_dir = os.path.join(tmp_dir, "config")
    os.makedirs(cfg_dir)
    import json

    with open(os.path.join(cfg_dir, "config.json"), "w") as f:
        json.dump({"palace_path": palace_path}, f)
    return MempalaceConfig(config_dir=cfg_dir)


@pytest.fixture
def collection(palace_path):
    """A ChromaDB collection pre-seeded in the temp palace."""
    # Through the backend's own client factory: a client opened for this directory is
    # recorded for it, so the product code under test shares it instead of refusing it.
    client = ChromaBackend.make_client(palace_path)
    col = client.get_or_create_collection(
        "mempalace_drawers",
        metadata={"hnsw:space": "cosine"},
        embedding_function=_TEST_EMBEDDING_FUNCTION,
    )
    yield col
    try:
        client.delete_collection("mempalace_drawers")
    finally:
        # close() (not a bare dereference) releases chromadb's rust-side SQLite/HNSW
        # file handles (#1128 Windows CI); routed through native_lifecycle so a later
        # session teardown cannot double-close it (fork mempalace#50).
        close_chroma_client(client)


@pytest.fixture
def seeded_collection(collection):
    """Collection with a handful of representative drawers."""
    collection.add(
        ids=[
            "drawer_proj_backend_aaa",
            "drawer_proj_backend_bbb",
            "drawer_proj_frontend_ccc",
            "drawer_notes_planning_ddd",
        ],
        documents=[
            "The authentication module uses JWT tokens for session management. "
            "Tokens expire after 24 hours. Refresh tokens are stored in HttpOnly cookies.",
            "Database migrations are handled by Alembic. We use PostgreSQL 15 "
            "with connection pooling via pgbouncer.",
            "The React frontend uses TanStack Query for server state management. "
            "All API calls go through a centralized fetch wrapper.",
            "Sprint planning: migrate auth to passkeys by Q3. "
            "Evaluate ChromaDB alternatives for vector search.",
        ],
        metadatas=[
            {
                "wing": "project",
                "room": "backend",
                "source_file": "auth.py",
                "chunk_index": 0,
                "added_by": "miner",
                "filed_at": "2026-01-01T00:00:00",
            },
            {
                "wing": "project",
                "room": "backend",
                "source_file": "db.py",
                "chunk_index": 0,
                "added_by": "miner",
                "filed_at": "2026-01-02T00:00:00",
            },
            {
                "wing": "project",
                "room": "frontend",
                "source_file": "App.tsx",
                "chunk_index": 0,
                "added_by": "miner",
                "filed_at": "2026-01-03T00:00:00",
            },
            {
                "wing": "notes",
                "room": "planning",
                "source_file": "sprint.md",
                "chunk_index": 0,
                "added_by": "miner",
                "filed_at": "2026-01-04T00:00:00",
            },
        ],
    )
    return collection


def pytest_configure(config):
    """On Windows, replace coverage's fail_under with the pyproject Windows gate."""
    from coverage_gate import apply_platform_threshold

    apply_platform_threshold(config)


@pytest.fixture
def kg(tmp_dir):
    """An isolated KnowledgeGraph using a temp SQLite file."""
    db_path = os.path.join(tmp_dir, "test_kg.sqlite3")
    graph = KnowledgeGraph(db_path=db_path)
    yield graph
    graph.close()


@pytest.fixture
def seeded_kg(kg):
    """KnowledgeGraph pre-loaded with sample triples."""
    kg.add_entity("Alice", entity_type="person")
    kg.add_entity("Max", entity_type="person")
    kg.add_entity("swimming", entity_type="activity")
    kg.add_entity("chess", entity_type="activity")

    kg.add_triple("Alice", "parent_of", "Max", valid_from="2015-04-01")
    kg.add_triple("Max", "does", "swimming", valid_from="2025-01-01")
    kg.add_triple("Max", "does", "chess", valid_from="2024-06-01")
    kg.add_triple("Alice", "works_at", "Acme Corp", valid_from="2020-01-01", valid_to="2024-12-31")
    kg.add_triple("Alice", "works_at", "NewCo", valid_from="2025-01-01")

    return kg


# ── Failure diagnostics (mempalace#41 / #24) ────────────────────────────
#
# Two flaky-under-load occurrences in TestDiaryIngest each lost their
# traceback: the pre-push runner invoked pytest with just `-q`, and neither
# occurrence recorded attempt counts or elapsed time for the bounded-retry
# helpers on the suspected path. The two pieces below close that gap:
#
# 1. `pytest_runtest_makereport` attaches a sanitized section to the current
#    failed setup/call report before pytest emits that report.
# 2. `_readback_and_lock_diagnostics` wraps the two managed-write readback
#    helpers named in #41 (`_collection_rows_for_ids`,
#    `_verify_managed_write_readback`) to count calls and track elapsed
#    time, and resets then reads `palace.get_mine_lock_stats()` for the
#    current test's mine_lock attempt counters. The makereport hook attaches
#    a diagnostics section to the actual failed setup/call report before
#    pytest emits it. It adds only a bounded,
#    pseudonymous metrics section to pytest's own report. Full traceback text
#    and raw node IDs can contain source paths, fixture values, or assertion
#    data, so this fixture never materializes a separate local artifact.
_DIAGNOSTICS_SCHEMA = "mempalace-test-failure-diagnostics/v1"
_DIAGNOSTICS_MAX_BYTES = 4096


def _build_sanitized_failure_diagnostics(
    *,
    nodeid: str,
    phase: str,
    stats: dict,
    mine_lock_stats: dict,
) -> str:
    """Build one bounded metrics-only report section without raw test data."""
    artifact = {
        "schema": _DIAGNOSTICS_SCHEMA,
        "phase": phase,
        "test_id_sha256": hashlib.sha256(nodeid.encode("utf-8")).hexdigest(),
        "readback": {
            "collection_rows_for_ids_calls": int(stats["collection_rows_for_ids_calls"]),
            "collection_rows_for_ids_elapsed_max": float(
                stats["collection_rows_for_ids_elapsed_max"]
            ),
            "verify_managed_write_readback_calls": int(
                stats["verify_managed_write_readback_calls"]
            ),
            "verify_managed_write_readback_elapsed_max": float(
                stats["verify_managed_write_readback_elapsed_max"]
            ),
        },
        "mine_lock": {
            "attempts": int(mine_lock_stats["attempts"]),
            "successful_acquisitions": int(mine_lock_stats["successful_acquisitions"]),
            "failed_acquisitions": int(mine_lock_stats["failed_acquisitions"]),
            "max_attempt_seconds": float(mine_lock_stats["max_attempt_seconds"]),
            "max_successful_acquire_seconds": float(
                mine_lock_stats["max_successful_acquire_seconds"]
            ),
        },
    }
    encoded = json.dumps(artifact, allow_nan=False, ensure_ascii=True, sort_keys=True).encode(
        "utf-8"
    )
    if len(encoded) > _DIAGNOSTICS_MAX_BYTES:
        return '{"schema":"mempalace-test-failure-diagnostics/v1","status":"omitted-size-cap"}'
    return encoded.decode("utf-8")


def _note_test_progress(nodeid: str, phase: str) -> None:
    """Best-effort progress receipt: diagnostics must never fail a test.

    Several tests monkeypatch ``os.replace``/``open`` to inject publish or
    ENOSPC failures. A receipt write that hits such a patch must not raise
    out of a runtest hook: a raising teardown hook skips fixture teardown,
    so the patch would never be undone and every later test on the worker
    would fail.
    """
    try:
        _NATIVE_LIFECYCLE_MONITOR.note_test(nodeid, phase)
    except OSError:
        pass


def pytest_runtest_setup(item):
    """Record the current test before it runs so a killed pre-push child
    still has last-test/progress evidence on disk (mempalace#50)."""
    _note_test_progress(item.nodeid, "setup")


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    diagnostic_state = getattr(item, "_mempalace_failure_diagnostic_state", None)
    if diagnostic_state is not None and rep.when in {"setup", "call"} and rep.failed:
        diagnostics = _build_sanitized_failure_diagnostics(
            nodeid=item.nodeid,
            phase=rep.when,
            stats=diagnostic_state["stats"],
            mine_lock_stats=diagnostic_state["palace"].get_mine_lock_stats(),
        )
        # pytest emits this report after the hook returns. Appending directly
        # to the current TestReport is intentionally different from calling
        # item.add_report_section during fixture teardown, which would land on
        # a later teardown report and be invisible beside the actual failure.
        rep.sections.append(("mempalace safe diagnostics", diagnostics))
    setattr(item, f"rep_{rep.when}", rep)


@pytest.fixture(autouse=True)
def _readback_and_lock_diagnostics(request, monkeypatch):
    try:
        from mempalace import palace, write_receipts as wr
    except ImportError:
        yield
        return

    stats = {
        "collection_rows_for_ids_calls": 0,
        "collection_rows_for_ids_elapsed_max": 0.0,
        "verify_managed_write_readback_calls": 0,
        "verify_managed_write_readback_elapsed_max": 0.0,
    }

    orig_rows = wr._collection_rows_for_ids
    orig_verify = wr._verify_managed_write_readback

    def _wrapped_rows(*args, **kwargs):
        started = time.monotonic()
        try:
            return orig_rows(*args, **kwargs)
        finally:
            elapsed = time.monotonic() - started
            stats["collection_rows_for_ids_calls"] += 1
            if elapsed > stats["collection_rows_for_ids_elapsed_max"]:
                stats["collection_rows_for_ids_elapsed_max"] = elapsed

    def _wrapped_verify(*args, **kwargs):
        started = time.monotonic()
        try:
            return orig_verify(*args, **kwargs)
        finally:
            elapsed = time.monotonic() - started
            stats["verify_managed_write_readback_calls"] += 1
            if elapsed > stats["verify_managed_write_readback_elapsed_max"]:
                stats["verify_managed_write_readback_elapsed_max"] = elapsed

    monkeypatch.setattr(wr, "_collection_rows_for_ids", _wrapped_rows)
    monkeypatch.setattr(wr, "_verify_managed_write_readback", _wrapped_verify)

    # The counters are diagnostic-only and process-local in pytest. Resetting
    # them before this test prevents an earlier contention test from being
    # misattributed to a later failure.
    palace.reset_mine_lock_stats()
    request.node._mempalace_failure_diagnostic_state = {"palace": palace, "stats": stats}
    try:
        yield
    finally:
        delattr(request.node, "_mempalace_failure_diagnostic_state")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item):
    # After the fixtures are torn down, so the write sees no test's patches.
    yield
    _note_test_progress(item.nodeid, "teardown")


def pytest_sessionfinish(session, exitstatus):
    """Release leftover native sessions and persist the caller receipt."""
    if bound_native_lifecycle_enabled():
        release_native_sessions()
    _NATIVE_LIFECYCLE_MONITOR.write_receipt(final=True)


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    receipt = _NATIVE_LIFECYCLE_MONITOR.build_receipt(final=True)
    terminalreporter.write_sep("-", "mempalace native lifecycle (#50)")
    terminalreporter.write_line(
        "peak_threads={threads} peak_handles={handles} "
        "private_bytes={private} duration_s={duration} last_test={last} "
        "receipt={receipt}".format(
            threads=receipt["peak"]["threads"],
            handles=receipt["peak"]["handles"],
            private=receipt["peak"]["private_bytes"],
            duration=receipt["duration_seconds"],
            last=receipt["last_test"] or "(none)",
            receipt=_NATIVE_LIFECYCLE_MONITOR.receipt_path,
        )
    )
