"""Own only artifact directories allocated for INSO's Playwright CDP connections."""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import time
from pathlib import Path
from uuid import uuid4

from .app_paths import playwright_artifacts_dir

_LOG = logging.getLogger(__name__)
_MARKER = re.compile(r"cdp-[0-9a-f]{32}\.lock")


def _lock(marker):
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(marker.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _is_link(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _discard(marker, path: Path) -> None:
    """Remove owned scratch while the marker is locked. Retry on the next attach."""
    try:
        directory = path.with_suffix("")
        if directory.exists() and not _is_link(directory):
            shutil.rmtree(directory)
    except OSError as exc:
        _LOG.debug("CDP artifact cleanup deferred (%s)", type(exc).__name__)
        marker.close()
        return
    marker.close()
    try:
        path.unlink(missing_ok=True)
    except OSError:
        # Another process may have opened the marker for its own cleanup pass.
        pass


def _reap(root: Path) -> None:
    for path in root.glob("cdp-*.lock"):
        try:
            if not _MARKER.fullmatch(path.name) or not path.is_file() or _is_link(path):
                continue
            # Do not contend with a new owner between exclusive creation of
            # its marker and creation of its directory. Old marker-only
            # leftovers from interrupted initialization are also reclaimable.
            if not path.with_suffix("").exists() and time.time() - path.stat().st_mtime < 60:
                continue
            marker = path.open("r+b")
        except OSError:
            continue
        try:
            _lock(marker)
        except OSError:
            marker.close()  # A live connection still owns this directory.
        else:
            _discard(marker, path)


def connect_with_artifacts(chromium, endpoint, **options):
    """Allocate once per real connection and release on disconnect or driver stop."""
    from playwright.sync_api import BrowserType

    if not isinstance(chromium, BrowserType):
        # Existing adapter doubles have no on-disk driver lifecycle.
        return chromium.connect_over_cdp(endpoint, artifacts_dir=playwright_artifacts_dir(), **options)

    root = playwright_artifacts_dir()
    if _is_link(root):
        raise OSError("The Playwright artifact folder must not be a reparse point")
    _reap(root)
    name = f"cdp-{uuid4().hex}"
    path = root / f"{name}.lock"
    # Lock before creating any payload directory. An interrupted initialization
    # can therefore leave at most a marker or a reclaimable marked directory.
    marker = path.open("x+b")
    try:
        _lock(marker)
        if not path.exists():
            raise OSError("Playwright artifact marker disappeared during initialization")
    except BaseException:
        marker.close()
        raise
    try:
        directory = root / name
        directory.mkdir()
        browser = chromium.connect_over_cdp(endpoint, artifacts_dir=directory, **options)
    except BaseException:
        _discard(marker, path)
        raise

    # Playwright 1.63 does not emit Browser.disconnected when its driver is
    # stopped through sync_playwright(). Stop does emit Connection.close after
    # the driver exits. Use both notifications without closing Chrome or tabs.
    connection = browser._impl_obj._connection

    def release(*_args):
        if not marker.closed:
            _discard(marker, path)

    def disconnected(_browser):
        connection.remove_listener("close", release)
        release()

    connection.once("close", release)
    browser.once("disconnected", disconnected)
    return browser
