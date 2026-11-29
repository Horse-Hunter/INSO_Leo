"""Safety and lifecycle boundaries for project-local scratch."""

import os
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright import sync_api

from src.core import cdp_artifacts


@pytest.fixture
def checkout(tmp_path):
    guard_source = Path(__file__).resolve().parents[2] / "conftest.py"
    guard = tmp_path / "conftest.py"
    guard.write_bytes(guard_source.read_bytes())
    (tmp_path / "test_smoke.py").write_text(
        "def test_tmp(tmp_path): assert tmp_path.is_dir()\n", encoding="utf-8"
    )
    return tmp_path, runpy.run_path(str(guard))["_test_temp_root"]


@pytest.mark.parametrize("case", ["default", "cli", "env", "ini"])
def test_effective_pytest_basetemp_inputs(checkout, case):
    project, _validate = checkout
    protected = project / "runtime"
    protected.mkdir()
    sentinel = protected / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    env = os.environ | {
        "PYTEST_ADDOPTS": "",
        "PYTEST_DEBUG_TEMPROOT": str(protected),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    args = []
    if case == "cli":
        args = ["--basetemp", "runtime"]
    elif case == "env":
        env["PYTEST_ADDOPTS"] = "--basetemp=runtime"
    elif case == "ini":
        (project / "pytest.ini").write_text("[pytest]\naddopts = --basetemp=runtime\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *args], cwd=project, env=env,
        capture_output=True, text=True, timeout=25,
    )
    assert sentinel.read_text(encoding="utf-8") == "keep"
    if case == "default":
        assert result.returncode == 0, result.stderr
        assert list((project / ".tmp/pytest").glob("pytest-of-*/pytest-0"))
    else:
        assert result.returncode == 4
        assert "Unsafe pytest temporary directory" in result.stderr


def test_explicit_base_is_strictly_below_scratch(checkout):
    project, validate = checkout
    scratch = project / ".tmp" / "pytest"
    for invalid in (
        project, project / "runtime", project / "dist", project / "src",
        scratch, scratch / ".." / ".." / "runtime", scratch / "pytest-of-Leo" / "pytest-0",
    ):
        with pytest.raises(ValueError):
            validate(SimpleNamespace(option=SimpleNamespace(basetemp=invalid)))
    explicit = scratch / "manual" / "run"
    assert validate(SimpleNamespace(option=SimpleNamespace(basetemp=explicit))) == scratch
    assert explicit.parent.is_dir()


def test_reparse_path_is_rejected(checkout):
    project, validate = checkout
    protected = project / "runtime"
    protected.mkdir()
    scratch = project / ".tmp" / "pytest"
    scratch.mkdir(parents=True)
    link = scratch / "linked"
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(protected)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(protected, target_is_directory=True)
    with pytest.raises(ValueError):
        validate(SimpleNamespace(option=SimpleNamespace(basetemp=link / "child")))


def test_cdp_reclaims_disconnected_failed_and_unlocked_artifacts(tmp_path, monkeypatch):
    from pyee import EventEmitter

    connection = EventEmitter()

    class FakeChromium:
        def connect_over_cdp(self, _endpoint, *, artifacts_dir):
            (artifacts_dir / "artifact").write_bytes(b"sample")
            if fail:
                raise ValueError("attach failed")
            browser = EventEmitter()
            browser._impl_obj = SimpleNamespace(_connection=connection)
            return browser

    monkeypatch.setattr(sync_api, "BrowserType", FakeChromium)
    monkeypatch.setattr(cdp_artifacts, "playwright_artifacts_dir", lambda: tmp_path)
    stale = tmp_path / ("cdp-" + "a" * 32)
    stale.mkdir()
    stale.with_suffix(".lock").touch()
    (stale / "artifact").touch()
    unrelated = tmp_path / "other"
    unrelated.mkdir()

    fail = False
    first = cdp_artifacts.connect_with_artifacts(FakeChromium(), "loopback")
    assert not stale.exists()
    second = cdp_artifacts.connect_with_artifacts(FakeChromium(), "loopback")
    assert len(list(tmp_path.glob("cdp-*/artifact"))) == 2
    first.emit("disconnected", first)
    assert len(list(tmp_path.glob("cdp-*/artifact"))) == 1
    connection.emit("close")
    assert list(tmp_path.iterdir()) == [unrelated]

    fail = True
    with pytest.raises(ValueError, match="attach failed"):
        cdp_artifacts.connect_with_artifacts(FakeChromium(), "loopback")
    assert list(tmp_path.iterdir()) == [unrelated]
