"""PyInstaller entry shim and non-secret frozen credential readiness probe."""

import json
import os
import re
import sys
from pathlib import Path


def _diagnose_vault() -> int:
    """Write only readiness booleans and safe error class names to local logs."""
    from src.core._vault_backend import _default_module_path
    from src.core.app_paths import app_root
    from src.core.credential_provider import _discover_pwsh
    from src.research.credentials import CoreResearchCredentials

    local_app_data = os.environ.get("LOCALAPPDATA")
    canonical_vault = (
        Path(local_app_data) / "INSO_Leo" / "credential-vault.json"
        if local_app_data
        else None
    )
    sites = CoreResearchCredentials().site_readiness()

    def safe_reason(reason: str | None) -> str | None:
        if reason is None:
            return None
        return (
            reason
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*Error", reason)
            else "CredentialError"
        )

    report = {
        "canonical_vault_exists": bool(canonical_vault and canonical_vault.is_file()),
        "module_exists": Path(_default_module_path()).is_file(),
        "powershell_discovered": bool(_discover_pwsh()),
        "vault_override_set": bool(os.environ.get("INSO_CREDENTIAL_VAULT_PATH")),
        "powershell_override_set": bool(os.environ.get("INSO_CREDENTIAL_PWSH")),
        "sites": [
            {
                "site_id": item.site_id,
                "available": item.available,
                "reason": safe_reason(item.reason),
            }
            for item in sites
        ],
    }
    if Path(sys.executable).stem in {"INSO_V1.4", "INSO_V1.5", "INSO_V1.6"}:
        from src.core import get_login
        try:
            login = get_login("imap.qq.com")
            try:
                report["imap_ready"] = login.username.strip().lower() == "linan229@qq.com" and bool(login.password)
            finally:
                del login
        except Exception:  # noqa: BLE001 - readiness only; never expose credential details
            report["imap_ready"] = False
    log_dir = app_root() / "runtime" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "credential-readiness.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return (
        0
        if (
            report["canonical_vault_exists"]
            and report["module_exists"]
            and report["powershell_discovered"]
            and not report["vault_override_set"]
            and not report["powershell_override_set"]
            and all(item.available for item in sites)
            and report.get("imap_ready", True)
        )
        else 1
    )


def _self_check() -> int:
    """Check bundled GUI dependencies without opening a window or runtime."""
    try:
        import tkinter

        interpreter = tkinter.Tcl()
        interpreter.eval("info patchlevel")
        import customtkinter  # noqa: F401 - import is the packaging check

        from src.gui import main  # noqa: F401 - import is the packaging check
        if Path(sys.executable).stem in {"INSO_V1.4", "INSO_V1.5", "INSO_V1.6"}:
            from io import BytesIO
            from zoneinfo import ZoneInfo

            from pypdf import PdfReader, PdfWriter
            ZoneInfo("Asia/Shanghai")
            writer = PdfWriter()
            writer.add_blank_page(width=100, height=100)
            stream = BytesIO()
            writer.write(stream)
            if len(PdfReader(BytesIO(stream.getvalue()), strict=True).pages) != 1:
                return 1
    except Exception:  # noqa: BLE001 - frozen dependency probe must return a safe exit code
        return 1
    return 0


def _api_self_check() -> int:
    """Prove the frozen build can import and construct the Sheets API transport.

    Reads only the local configuration and the local key file: no spreadsheet is
    read, no token is printed, no business module starts. Exists so the frozen
    dependency gate can be checked on the artifact itself instead of inferring it
    from a directory listing.
    """
    from src.core.app_paths import app_root, runtime_config_path
    from src.sheets.google_api_service import (
        GoogleApiSheetsService,
        build_service_account_sheets_service,
    )
    from src.sheets.google_oauth import (
        GoogleSheetsAuthorizationError,
        GoogleSheetsDependencyError,
    )

    root = app_root()
    report = {"config_present": False, "enabled": False, "outcome": "NO_CONFIG"}
    path = runtime_config_path("production.json", root=root)
    if path.is_file():
        report.update(config_present=True, outcome="DISABLED")
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            section = config.get("google_api")
            enabled = isinstance(section, dict) and section.get("enabled") is True
            report["enabled"] = enabled
            if enabled:
                key = section.get("service_account_file")
                report["key_configured"] = isinstance(key, str) and bool(key)
                service = build_service_account_sheets_service(key)
                report["transport_built"] = isinstance(service, GoogleApiSheetsService)
                report["outcome"] = "TRANSPORT_READY"
        except GoogleSheetsDependencyError:
            report["outcome"] = "DEPENDENCY_MISSING"
        except GoogleSheetsAuthorizationError:
            report["outcome"] = "AUTHORIZATION_REJECTED"
        except Exception as exc:  # noqa: BLE001 - report a class name only
            report["outcome"] = "CHECK_FAILED"
            report["error_class"] = type(exc).__name__
    directory = root / "runtime" / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "v16-api-self-check.json").write_text(
        json.dumps(report, ensure_ascii=False), encoding="utf-8"
    )
    return 0 if report["outcome"] in {"NO_CONFIG", "DISABLED", "TRANSPORT_READY"} else 1


def _preview_self_check() -> int:
    """Prove the packaged GUI opens, closes and reopens in safe preview.

    RFQ-021 acceptance: the release build must render the dashboard with no
    business thread, no mail service, no process-service start and a disabled
    Start, and it must survive a second launch (the single-instance guard and
    the Tk teardown both have to be clean).
    """
    from pathlib import Path as _Path
    import sys as _sys

    _repo = _Path(__file__).resolve().parents[1]
    if str(_repo) not in _sys.path:  # source-mode run; the frozen build has pathex
        _sys.path.insert(0, str(_repo))

    from src.gui.app import InsoDashboardApp
    from src.launcher.backend import ProductionBackend
    from src.launcher.single_instance import PREVIEW_MUTEX_NAME, SingleInstanceGuard

    rounds = []
    for index in range(2):
        guard = SingleInstanceGuard(name=PREVIEW_MUTEX_NAME)
        if not guard.acquire():
            rounds.append({"round": index + 1, "acquired": False})
            return _write_preview_report(rounds, ok=False)
        backend = ProductionBackend(preview_mode=True, enforce_scope=True)
        app = None
        try:
            app = InsoDashboardApp(backend)
            app._root.withdraw()
            app._root.update_idletasks()
            app._root.update()
            rounds.append({
                "round": index + 1,
                "acquired": True,
                "title": app._root.title(),
                "blockers": list(backend.scope_blockers()),
                "start_button": app._action_button.cget("text"),
                "start_state": str(app._action_button.cget("state")),
                "business_thread_started": backend._thread is not None,
                "order_thread_started": backend._order_mail_thread is not None,
                "mail_service_started": backend._mail_research_service is not None,
                "process_services_consumed": backend._mail_initial_start_consumed,
                "state": backend.get_status().state.value,
            })
        finally:
            if app is not None:
                app._finish_close()
            backend.shutdown()
            guard.release()
    ok = len(rounds) == 2 and all(
        item.get("acquired") is True
        and item.get("blockers") == ["PREVIEW_ONLY"]
        and item.get("start_state") == "disabled"
        and item.get("business_thread_started") is False
        and item.get("order_thread_started") is False
        and item.get("mail_service_started") is False
        and item.get("process_services_consumed") is False
        for item in rounds
    )
    return _write_preview_report(rounds, ok=ok)


def _write_preview_report(rounds, *, ok: bool) -> int:
    import json as _json

    from src.core.app_paths import app_root

    directory = app_root() / "runtime" / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "v16-preview-self-check.json").write_text(
        _json.dumps({"ok": ok, "rounds": rounds}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return 0 if ok else 1


def _idle_self_check() -> int:
    """Construct and render the real idle dashboard; never press Start or acquire CDP."""
    from src.core.app_paths import app_root, application_name
    from src.gui.app import InsoDashboardApp
    from src.gui.contracts import RunState
    from src.launcher.backend import ProductionBackend

    backend = ProductionBackend()
    app = None
    try:
        app = InsoDashboardApp(backend)
        app._root.withdraw()
        app._action_button.configure(state="disabled")
        app._root.update_idletasks()
        app._root.update()
        report = {
            "title": app._root.title(),
            "state": backend.get_status().state.value,
            "business_thread_started": backend._thread is not None,
            "order_thread_started": backend._order_mail_thread is not None,
            "order_action": app._order_mail_button.cget("text"),
            "gui_rendered": True,
            "start_action": app._action_button.cget("text"),
        }
        directory = app_root() / "runtime" / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "v13-idle-self-check.json").write_text(
            json.dumps(report, ensure_ascii=False), encoding="utf-8"
        )
        return (
            0
            if report["title"] == "INSO LEO " + application_name().replace("INSO_", "") + " — Procurement Automation Control Center"
            and backend.get_status().state is RunState.STOPPED
            and not report["business_thread_started"]
            and not report["order_thread_started"]
            else 1
        )
    finally:
        if app is not None:
            app._finish_close()
        backend.shutdown()


def _cdp_artifact_usage(root):
    """Summarize diagnostics without recording any artifact contents."""
    entries = list(root.rglob("*"))
    files = [path for path in entries if path.is_file()]
    directories = [path for path in entries if path.is_dir()]
    return {
        "files": len(files),
        "directories": len(directories),
        "bytes": sum(path.stat().st_size for path in files),
        "open_directory_names": sorted(
            path.name for path in directories if path.parent == root and path.name.startswith("cdp-")
        ),
    }


def _cdp_self_check() -> int:
    """Prove the frozen driver attaches; never launch/close Chrome or run business."""
    from src.core.app_paths import app_root, runtime_config_path
    from src.launcher.browser_bootstrap import (
        BrowserBootstrapError,
        _read_cdp_version,
        acquire_cdp_browser,
    )
    from src.research.runtime import load_runtime_config

    root = app_root()
    handle = None
    artifacts = root / "runtime" / "playwright-artifacts"
    report = {
        "connected": False,
        "business_started": False,
        "artifact_path": str(artifacts.resolve()),
        "artifacts_before": _cdp_artifact_usage(artifacts),
    }
    try:
        config = json.loads(runtime_config_path("production.json", root=root).read_text(encoding="utf-8"))
        research = load_runtime_config(runtime_config_path("research.json", root=root))
        if _read_cdp_version(research.cdp.cdp_url) is None:
            raise BrowserBootstrapError("CDP_ATTACH_FAILED")
        # A diagnostic only attaches to the already-running fixed session.
        handle = acquire_cdp_browser(
            research.cdp.cdp_url, root, config, probe=lambda _: True, no_defaults=True
        )
        report.update(connected=handle.browser.is_connected(),
                      unique_context=len(handle.browser.contexts) == 1,
                      page_count=sum(len(context.pages) for context in handle.browser.contexts),
                      artifacts_connected=_cdp_artifact_usage(artifacts))
    except Exception as exc:  # noqa: BLE001 - never persist raw browser/provider exceptions
        reason = getattr(exc, "reason_code", None)
        report["reason"] = reason if isinstance(reason, str) and re.fullmatch(r"[A-Z_]+", reason) else "CDP_CHECK_FAILED"
        report["error_class"] = type(exc).__name__
    finally:
        if handle is not None:
            handle.disconnect()  # No Browser.close, tab cleanup, workflow or SMTP.
    report["artifacts_after"] = _cdp_artifact_usage(artifacts)
    directory = root / "runtime" / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "v13-cdp-self-check.json").write_text(json.dumps(report), encoding="utf-8")
    return 0 if report["connected"] and report.get("unique_context") else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--watch-runtime"]:
        from src.core import watch_runtime

        if len(sys.argv) != 5 or not sys.argv[2].isdigit():
            raise SystemExit(2)
        raise SystemExit(watch_runtime(int(sys.argv[2]), sys.argv[3], sys.argv[4]))
    if sys.argv[1:] == ["--cdp-self-check"]:
        raise SystemExit(_cdp_self_check())
    if sys.argv[1:] == ["--preview-self-check"]:
        raise SystemExit(_preview_self_check())
    if sys.argv[1:] == ["--idle-self-check"]:
        raise SystemExit(_idle_self_check())
    if sys.argv[1:] == ["--api-self-check"]:
        raise SystemExit(_api_self_check())
    if sys.argv[1:] == ["--self-check"]:
        raise SystemExit(_self_check())
    if sys.argv[1:] == ["--diagnose-vault"]:
        raise SystemExit(_diagnose_vault())
    from importlib import import_module

    from src.core import run_monitored
    from src.core.app_paths import app_root

    raise SystemExit(run_monitored(lambda: import_module("src.gui.main").main, app_root()))
