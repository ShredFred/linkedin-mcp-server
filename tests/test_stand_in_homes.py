"""Stand-in homes: override, orphan pruning, own namespace."""

import os
from pathlib import Path

import conftest


def test_the_override_names_the_base(monkeypatch, tmp_path):
    monkeypatch.setenv(conftest._TEST_HOMES_ENV, str(tmp_path))
    assert conftest._test_homes_base() == tmp_path


def test_the_default_base_is_its_own_namespace(monkeypatch):
    monkeypatch.delenv(conftest._TEST_HOMES_ENV, raising=False)
    base = conftest._test_homes_base()
    assert base == Path(conftest._REAL_HOME) / ".linkedin-mcp-test-homes"


def test_orphans_go_and_living_runs_stay(tmp_path, monkeypatch):
    import psutil

    dead, alive = 999_999_991, os.getppid()
    monkeypatch.setattr(psutil, "pid_exists", lambda pid: pid == alive)
    for name in (str(dead), str(alive), str(os.getpid()), "keep-me"):
        (tmp_path / name / "x").mkdir(parents=True)
    conftest._prune_orphaned_homes(tmp_path)
    assert not (tmp_path / str(dead)).exists()
    assert (tmp_path / str(alive)).exists()
    assert (tmp_path / str(os.getpid())).exists()
    assert (tmp_path / "keep-me").exists()


def test_a_missing_base_is_not_an_error(tmp_path):
    conftest._prune_orphaned_homes(tmp_path / "absent")


def test_this_session_home_is_under_the_base():
    home = Path(os.environ["HOME"]).resolve()
    root = (conftest._test_homes_base() / str(os.getpid())).resolve()
    assert root in home.parents


def test_new_runs_only_prune_finished_workspaces(tmp_path, monkeypatch):
    tmp_path = tmp_path / "runs"
    tmp_path.mkdir()
    monkeypatch.setattr(conftest, "_RUN_TMP_ROOT", str(tmp_path))
    monkeypatch.setattr(conftest, "_RUN_TMP_KEEP", 2)
    for i, name in enumerate(("active", "completed", "latest")):
        root = tmp_path / name
        root.mkdir()
        if name != "active":
            (root / ".finished").touch()
        os.utime(root, (100 + i, 100 + i))

    conftest._prune_old_runs()

    assert sorted(p.name for p in tmp_path.iterdir()) == ["active", "latest"]
