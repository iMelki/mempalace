import os
import tempfile
import shutil
from pathlib import Path

import chromadb
import pytest

from mempalace.convo_miner import mine_convos
from mempalace.palace import file_already_mined


def _open_collection(palace_path: str, embedding_function):
    client = chromadb.PersistentClient(path=palace_path)
    col = client.get_collection("mempalace_drawers", embedding_function=embedding_function)
    return client, col


def test_convo_mining(test_embedding_function):
    tmpdir = tempfile.mkdtemp()
    with open(os.path.join(tmpdir, "chat.txt"), "w") as f:
        f.write(
            "> What is memory?\nMemory is persistence.\n\n> Why does it matter?\nIt enables continuity.\n\n> How do we build it?\nWith structured storage.\n"
        )

    palace_path = os.path.join(tmpdir, "palace")
    mine_convos(tmpdir, palace_path, wing="test_convos")

    client, col = _open_collection(palace_path, test_embedding_function)
    assert col.count() >= 2

    # Verify search works
    results = col.query(query_texts=["memory persistence"], n_results=1)
    assert len(results["documents"][0]) > 0

    shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_convos_does_not_reprocess_short_files(capsys, test_embedding_function):
    """Files below MIN_CHUNK_SIZE get a sentinel so they are skipped on re-run."""
    tmpdir = tempfile.mkdtemp()
    try:
        # A file too short to produce any chunks
        with open(os.path.join(tmpdir, "tiny.txt"), "w") as f:
            f.write("hi")

        palace_path = os.path.join(tmpdir, "palace")

        # First run -- file is processed (sentinel written)
        mine_convos(tmpdir, palace_path, wing="test")
        capsys.readouterr()  # drain output

        # Verify sentinel was written (resolve path -- macOS /var -> /private/var)
        resolved_file = str(Path(tmpdir).resolve() / "tiny.txt")
        client, col = _open_collection(palace_path, test_embedding_function)
        assert file_already_mined(col, resolved_file)

        # Second run -- file should be skipped
        mine_convos(tmpdir, palace_path, wing="test")
        out2 = capsys.readouterr().out
        assert "Files skipped (already filed): 1" in out2
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_convos_does_not_reprocess_empty_chunk_files(capsys):
    """Files that normalize but produce 0 exchange chunks get a sentinel."""
    tmpdir = tempfile.mkdtemp()
    try:
        # Content long enough to pass MIN_CHUNK_SIZE but with no exchange markers
        # (no "> " lines), so chunk_exchanges returns []
        with open(os.path.join(tmpdir, "no_exchanges.txt"), "w") as f:
            f.write("This is a plain paragraph without any exchange markers. " * 5)

        palace_path = os.path.join(tmpdir, "palace")

        mine_convos(tmpdir, palace_path, wing="test")
        mine_convos(tmpdir, palace_path, wing="test")
        out2 = capsys.readouterr().out
        assert "Files skipped (already filed): 1" in out2
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.mark.parametrize("orphan_has_version", [True, False])
def test_mine_convos_rebuilds_stale_drawers_after_schema_bump(
    capsys, test_embedding_function, orphan_has_version
):
    """When stored drawers have an older normalize_version, the next mine
    silently purges them and refiles — no manual erase required.

    This is what makes the strip_noise upgrade apply to existing corpora:
    users just run `mempalace mine` again and old noise-filled drawers get
    replaced with clean ones."""
    from mempalace.palace import NORMALIZE_VERSION

    tmpdir = tempfile.mkdtemp()
    try:
        convo_path = Path(tmpdir) / "chat.txt"
        convo_path.write_text(
            "> What is memory?\nMemory is persistence.\n\n"
            "> Why does it matter?\nIt enables continuity.\n\n"
            "> How do we build it?\nWith structured storage.\n"
        )
        palace_path = os.path.join(tmpdir, "palace")

        # First mine — stamps drawers with NORMALIZE_VERSION
        mine_convos(tmpdir, palace_path, wing="test")
        capsys.readouterr()

        client, col = _open_collection(palace_path, test_embedding_function)
        resolved = str(Path(tmpdir).resolve() / "chat.txt")
        first_pass = col.get(where={"source_file": resolved})
        first_ids = set(first_pass["ids"])
        assert first_ids, "first mine should produce drawers"
        for meta in first_pass["metadatas"]:
            assert meta.get("normalize_version") == NORMALIZE_VERSION

        # Simulate pre-v2 drawers: rewrite metadata to an older version,
        # and replace content with "noise" so we can see it get cleaned up.
        stale_metas = []
        for meta in first_pass["metadatas"]:
            stale = dict(meta)
            stale["normalize_version"] = 1
            stale_metas.append(stale)
        col.update(
            ids=list(first_pass["ids"]),
            documents=["STALE NOISE"] * len(first_pass["ids"]),
            metadatas=stale_metas,
        )
        # Add an extra orphan drawer that should also be purged. A legacy drawer written by
        # the miner carries its write timestamp (``filed_at``), which pins its version at the
        # store; an orphan without one cannot be verified, so it is held (see below).
        orphan_metadata = {
            "wing": "test",
            "room": "default",
            "source_file": resolved,
            "chunk_index": 999,
            "normalize_version": 1,
        }
        if orphan_has_version:
            orphan_metadata["filed_at"] = "2026-01-01T00:00:00"
        col.add(ids=["orphan_drawer"], documents=["OLD ORPHAN"], metadatas=[orphan_metadata])
        del col, client

        # Second mine — version gate should trigger rebuild
        mine_convos(tmpdir, palace_path, wing="test")
        out = capsys.readouterr().out
        assert "Files skipped (already filed): 0" in out, (
            "stale drawers should force a rebuild, not a skip"
        )

        client, col = _open_collection(palace_path, test_embedding_function)
        rebuilt = col.get(where={"source_file": resolved})
        # No stale content survived
        assert all("STALE NOISE" not in d for d in rebuilt["documents"])
        if orphan_has_version:
            # Orphan is gone
            assert "orphan_drawer" not in rebuilt["ids"]
            assert all("OLD ORPHAN" not in d for d in rebuilt["documents"])
        else:
            # A legacy row with no version information is recorded and left, never deleted
            # unverified, and it does not block the rebuild of the rest of the source.
            assert "orphan_drawer" in rebuilt["ids"]
            current = [
                m for i, m in zip(rebuilt["ids"], rebuilt["metadatas"]) if i != "orphan_drawer"
            ]
            assert current
        # All rebuilt drawers carry the current version
        for item_id, meta in zip(rebuilt["ids"], rebuilt["metadatas"]):
            if item_id != "orphan_drawer":
                assert meta.get("normalize_version") == NORMALIZE_VERSION
        del col, client
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
