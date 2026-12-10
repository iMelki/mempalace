"""A palace lock never creates a palace for a writer that was not asked to.

The lock names a directory, so ``mine_palace_lock`` creates a missing one on its explicit
create path (a first mine into a new palace). Offline writers (compress, dedup, repair) work on
an existing palace: pointed at a missing one they are refused and nothing is created.
"""

import argparse
import os
from unittest.mock import patch

import pytest

from mempalace import dedup
from mempalace.cli import cmd_compress
from mempalace.palace import (
    PalaceNotFound,
    exclusive_palace_writer,
    mine_palace_lock,
)


def _missing(tmp_path):
    """A path that does not exist, under a parent that does not exist either."""
    return tmp_path / "nowhere" / "palace"


def _assert_nothing_created(tmp_path, missing):
    assert not missing.exists()
    assert not missing.parent.exists()
    assert os.listdir(tmp_path) == []


def test_lock_refuses_a_missing_palace_when_not_asked_to_create(tmp_path):
    missing = _missing(tmp_path)
    with pytest.raises(PalaceNotFound):
        with mine_palace_lock(str(missing), create=False):
            pass
    _assert_nothing_created(tmp_path, missing)


def test_exclusive_writer_refuses_a_missing_palace_by_default(tmp_path):
    missing = _missing(tmp_path)
    with pytest.raises(PalaceNotFound):
        with exclusive_palace_writer(str(missing), operation="test"):
            pass
    _assert_nothing_created(tmp_path, missing)


def test_explicit_create_path_still_creates_the_palace(tmp_path):
    """The one legitimate creator: a first write into a new palace."""
    fresh = tmp_path / "fresh"
    with mine_palace_lock(str(fresh)) as identity:
        assert fresh.is_dir()
        assert os.path.samefile(identity.path, fresh)

    explicit = tmp_path / "explicit"
    with exclusive_palace_writer(str(explicit), operation="test", create=True):
        assert explicit.is_dir()


def test_first_mine_into_a_brand_new_palace_still_works(tmp_path):
    import chromadb

    from mempalace.miner import mine

    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text(
        "def main():\n    print('hello world')\n" * 20, encoding="utf-8"
    )
    (project / "mempalace.yaml").write_text(
        "wing: new_palace_project\nrooms:\n  - name: general\n    description: General\n",
        encoding="utf-8",
    )
    palace = tmp_path / "palace"
    assert not palace.exists()

    mine(str(project), str(palace))

    col = chromadb.PersistentClient(path=str(palace)).get_collection("mempalace_drawers")
    assert col.count() > 0


@pytest.mark.parametrize("dry_run", [True, False])
def test_compress_creates_no_palace(tmp_path, dry_run):
    missing = _missing(tmp_path)
    args = argparse.Namespace(palace=str(missing), wing=None, dry_run=dry_run, config=None)
    with pytest.raises(SystemExit) as exc:
        cmd_compress(args)
    assert exc.value.code == 1
    _assert_nothing_created(tmp_path, missing)


def test_dedup_apply_creates_no_palace(tmp_path):
    missing = _missing(tmp_path)
    with patch.object(dedup, "ChromaBackend") as backend_cls:
        with pytest.raises(PalaceNotFound):
            dedup.dedup_palace(palace_path=str(missing), dry_run=False)
        backend_cls.assert_not_called()
    _assert_nothing_created(tmp_path, missing)


def test_dedup_same_filename_apply_creates_no_palace(tmp_path):
    missing = _missing(tmp_path)
    with patch.object(dedup, "ChromaBackend") as backend_cls:
        with pytest.raises(PalaceNotFound):
            dedup.apply_same_filename_dedup(palace_path=str(missing), dry_run=False)
        backend_cls.assert_not_called()
    _assert_nothing_created(tmp_path, missing)


def test_dedup_cli_exits_1_for_a_missing_palace(tmp_path, capsys):
    missing = _missing(tmp_path)
    with pytest.raises(SystemExit) as exc:
        with patch.object(dedup, "ChromaBackend"):
            from mempalace.palace import exit_75_when_write_locked

            with exit_75_when_write_locked():
                dedup.dedup_palace(palace_path=str(missing), dry_run=False)
    assert exc.value.code == 1
    assert "no palace found" in capsys.readouterr().err
    _assert_nothing_created(tmp_path, missing)


@pytest.fixture
def clean_home(tmp_path, monkeypatch):
    """A synthetic home with no ``.mempalace`` in it, so the lock directory does not exist."""
    home = tmp_path / "home"
    home.mkdir()
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(home))
    monkeypatch.setenv("HOMEDRIVE", os.path.splitdrive(str(home))[0] or "C:")
    monkeypatch.setenv("HOMEPATH", os.path.splitdrive(str(home))[1] or str(home))
    assert not (home / ".mempalace").exists()
    return home


@pytest.mark.parametrize("target", [("locks",), ()], ids=["target-is-lock-dir", "target-is-parent"])
@pytest.mark.parametrize("via", ["lock", "exclusive_writer"])
def test_missing_target_that_is_or_holds_the_lock_dir_is_refused(clean_home, target, via):
    """Creating the lock directory first would create such a target and let the writer in."""
    missing = clean_home.joinpath(".mempalace", *target)
    with pytest.raises(PalaceNotFound):
        if via == "lock":
            with mine_palace_lock(str(missing), create=False):
                pass
        else:
            with exclusive_palace_writer(str(missing), operation="test"):
                pass
    assert not missing.exists()
    assert not (clean_home / ".mempalace").exists()
    assert os.listdir(clean_home) == []


@pytest.mark.parametrize("via", ["lock", "exclusive_writer"])
def test_refused_unrelated_missing_target_leaves_no_lock_dir(clean_home, tmp_path, via):
    missing = tmp_path / "elsewhere" / "palace"
    with pytest.raises(PalaceNotFound):
        if via == "lock":
            with mine_palace_lock(str(missing), create=False):
                pass
        else:
            with exclusive_palace_writer(str(missing), operation="test"):
                pass
    assert not missing.parent.exists()
    assert not (clean_home / ".mempalace").exists()
