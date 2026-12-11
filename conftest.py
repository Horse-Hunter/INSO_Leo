"""Keep pytest's destructive basetemp operation inside its own scratch tree."""

import os
import stat
from pathlib import Path

import pytest


def _plain_directory(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if (
        not stat.S_ISDIR(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError(f"not a plain directory: {path}")


def _test_temp_root(config: pytest.Config) -> Path:
    project = Path(__file__).resolve().parent
    scratch = project / ".tmp" / "pytest"
    for directory in (scratch.parent, scratch):
        _plain_directory(directory)
        directory.mkdir(exist_ok=True)
    if scratch.resolve(strict=True) != scratch:
        raise ValueError("the pytest scratch root must remain inside the checkout")

    explicit = config.option.basetemp
    if explicit is None:
        from _pytest.tmpdir import get_user

        user = get_user() or "unknown"
        if any(char in user for char in "/\\:") or user.endswith((".", " ")):
            raise ValueError("invalid pytest temporary user directory name")
        # pytest owns this subtree and rotates its numbered runs. Its parent
        # must also be plain even if a previous run or user already created it.
        for directory in scratch.glob("pytest-of-*"):
            _plain_directory(directory)
            for entry in directory.iterdir():
                if entry.name.startswith(("pytest-", "garbage-")) and entry.name != "pytest-current":
                    _plain_directory(entry)
        return scratch

    requested = Path(explicit)
    candidate = requested.absolute()
    if ".." in requested.parts or not candidate.is_relative_to(scratch):
        raise ValueError("choose a subdirectory of .tmp/pytest")
    relative = candidate.relative_to(scratch)
    if not relative.parts or relative.parts[0].casefold().startswith("pytest-of-"):
        raise ValueError("choose a dedicated subdirectory outside pytest's numbered runs")
    directory = scratch
    for part in relative.parts:
        if os.name == "nt" and (":" in part or part.endswith((".", " ")) or Path(part).is_reserved()):
            raise ValueError("invalid Windows directory name")
        directory /= part
        _plain_directory(directory)
    if candidate.resolve() != candidate:
        raise ValueError("the resolved path differs from the requested scratch directory")
    candidate.parent.mkdir(parents=True, exist_ok=True)
    return scratch


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    # CLI, PYTEST_ADDOPTS and config-file addopts are all parsed at this point.
    # Validate before any session hook can call getbasetemp(), which may rmtree.
    try:
        scratch = _test_temp_root(config)
    except (OSError, RuntimeError, ValueError) as exc:
        raise pytest.UsageError(f"Unsafe pytest temporary directory: {exc}") from None
    settings = pytest.MonkeyPatch()
    config.add_cleanup(settings.undo)
    settings.setenv("PYTEST_DEBUG_TEMPROOT", str(scratch))

    config._inso_temp_guard_ready = True
