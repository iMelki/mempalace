"""Fixtures shared by the split MCP server tests."""

import pytest
from conftest import healthy_disposable_hnsw_probe


@pytest.fixture(autouse=True)
def _healthy_disposable_hnsw_probe(monkeypatch):
    """Report a healthy HNSW capacity for the disposable test palaces.

    The fork's capacity probe (#51) fails closed: a palace it cannot prove
    healthy -- including a fresh test palace with no flushed segment yet --
    routes search to the BM25-only fallback. Handler tests are about the
    handlers, so they get a proven-healthy probe unless a test replaces it;
    the probe itself is covered by the tests that patch it explicitly.
    """
    from mempalace import mcp_server

    healthy_disposable_hnsw_probe(monkeypatch)
    yield
    mcp_server._invalidate_hnsw_capacity_probe_cache()
