"""Production entry point: ``python -m src.gui.main``.

Use ``--mock`` only for GUI development and demonstrations.
"""

from __future__ import annotations

import argparse
import ctypes
import logging
import math
import re
import sys
import tkinter.messagebox
from logging.handlers import RotatingFileHandler
from pathlib import Path

from src.core.app_paths import app_root
from src.launcher import ProductionBackend
from src.launcher.diagnostics import (
    DIAGNOSTIC_ORIGIN_MODULES,
    LOGIN_FAILURE_REASONS,
    SECURITY_DETAIL_CODES,
)
from src.launcher.run_scope import ScopeError, parse_run_scope
from src.launcher.single_instance import PREVIEW_MUTEX_NAME, SingleInstanceGuard

from .app import InsoDashboardApp
from .mock_backend import MockBackend

#: A control-flow step label: lower case, hyphenated, ours. Nothing else fits,
#: so a caller cannot pass a path or a sentence through as a "step".
_STEP_LABEL = re.compile(r"[a-z][a-z0-9-]{0,31}")

#: A Python class name, which is all a cause is ever allowed to contribute.
_CAUSE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


class _SafeRuntimeLogFilter(logging.Filter):
    """Permit sanitized startup and launcher diagnostics only.

    The log is a support artifact the operator can open, so a record survives
    only when every word in it belongs to our own vocabulary. ``inso.startup``
    already speaks that way and passes through. Every other accepted logger is
    *rebuilt* from the structured extras the caller attached and never from the
    formatted message: the message is where page text, customer names and field
    values live, and it must not be able to smuggle itself into the file.
    """

    #: Loggers whose lines are rebuilt from validated extras, never from ``msg``.
    #: ``inso.diagnostics`` is what ``src/launcher/diagnostics.py`` emits on.
    _REBUILT = frozenset({"inso.diagnostics", "src.launcher.backend"})

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "inso.startup":
            return True
        if record.name not in self._REBUILT:
            return False
        record.msg = _sanitized_line(record)
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        return True


def _sanitized_line(record: logging.LogRecord) -> str:
    """Rebuild one record from our own vocabulary, or the generic launcher line.

    ``inso_step`` is a control-flow label such as ``parent-row-missing`` and
    ``inso_cause`` is an exception class name. Both are validated rather than
    truncated, so a caller that tries to put a path, a sentence or a field value
    in either one degrades to the generic line instead of leaking it.
    """

    runtime_reason = getattr(record, "runtime_reason", None)
    runtime_cause = getattr(record, "runtime_cause", None)
    if (isinstance(runtime_reason, str) and re.fullmatch(r"[A-Z_]{1,64}", runtime_reason)
            and isinstance(runtime_cause, str) and _CAUSE_NAME.fullmatch(runtime_cause)):
        runtime_stage = getattr(record, "runtime_stage", None)
        runtime_chain = getattr(record, "runtime_chain", None)
        # Both are our own vocabulary: a step label and a chain of class names.
        stage_suffix = (f" stage={runtime_stage}"
                        if isinstance(runtime_stage, str) and _STEP_LABEL.fullmatch(runtime_stage)
                        else "")
        chain_suffix = (f" chain={runtime_chain}"
                        if isinstance(runtime_chain, str)
                        and re.fullmatch(r"[A-Za-z_]{1,64}(?:<-[A-Za-z_]{1,64}){0,4}", runtime_chain)
                        else "")
        runtime_trigger = getattr(record, "runtime_trigger", None)
        trigger_suffix = (f" trigger={runtime_trigger}"
                          if isinstance(runtime_trigger, str)
                          and re.fullmatch(r"[A-Z][A-Z0-9_]{2,63}", runtime_trigger) else "")
        return (f"runtime fault reason={runtime_reason} cause={runtime_cause}"
                f"{trigger_suffix}{stage_suffix}{chain_suffix}")

    cycle = getattr(record,"cycle_id",None)
    scheduled = getattr(record, "scheduled_module", None)
    phase = getattr(record, "cycle_phase", None)
    seconds = getattr(record, "cycle_elapsed", None)
    due = getattr(record, "cycle_due_in", None)
    def valid_seconds(value):
        return (not isinstance(value, bool) and isinstance(value, (int, float))
                and math.isfinite(value) and value >= 0)
    if (isinstance(cycle, str) and re.fullmatch(r"cycle_[a-f0-9]{32}", cycle)
            and isinstance(scheduled, str) and scheduled in {"inquiry", "quotation", "tp"}
            and isinstance(phase, str) and phase in {"begin", "completed", "deferred", "paused", "stopped", "failed"}
            and valid_seconds(seconds) and (due is None or valid_seconds(due))):
        delay = "NONE" if due is None else f"{due:.3f}"
        return (f"cycle={cycle} scheduled_module={scheduled} phase={phase} "
                f"elapsed_s={seconds:.3f} due_in_s={delay}")
    module = getattr(record,"business_module",None)
    inquiry = getattr(record,"inquiry_id",None)
    stage = getattr(record,"stage",None)
    reason = getattr(record,"reason",None)
    if (isinstance(cycle,str) and re.fullmatch(r"cycle_[a-f0-9]{32}",cycle)
            and module in {"V1.2","V1.3"} and stage in {"purchase","quotation"}
            and (inquiry is None or isinstance(inquiry,str) and re.fullmatch(r"inq_[a-f0-9]{24,32}",inquiry))
            and isinstance(reason,str) and re.fullmatch(r"[A-Z_]{1,64}",reason)):
        return f"cycle={cycle} module={module} inquiry={inquiry or 'UNKNOWN'} stage={stage} result={reason}"
    diagnostic_inquiry = getattr(record, "diagnostic_inquiry", None)
    inquiry_suffix = (f" inquiry={diagnostic_inquiry}" if isinstance(diagnostic_inquiry, str)
                      and re.fullmatch(r"inq_[a-f0-9]{24,32}", diagnostic_inquiry) else "")
    login_phase = getattr(record, "inso_login_phase", None)
    login_reason = getattr(record, "inso_login_reason", None)
    if (isinstance(login_phase, str) and login_phase in {"before", "after"}
            and isinstance(login_reason, str) and login_reason in LOGIN_FAILURE_REASONS):
        return f"purchase login phase={login_phase} reason={login_reason}{inquiry_suffix}"
    step = getattr(record, "inso_step", None)
    if not isinstance(step, str) or _STEP_LABEL.fullmatch(step) is None:
        return f"launcher event ({record.levelname})"
    cause = getattr(record, "inso_cause", None)
    suffix = (
        f" ({cause})"
        if isinstance(cause, str) and _CAUSE_NAME.fullmatch(cause) is not None
        else ""
    )
    detail = getattr(record, "inso_detail", None)
    origin = getattr(record, "inso_origin", None)
    extra = f" detail={detail}" if isinstance(detail, str) and detail in SECURITY_DETAIL_CODES else ""
    if isinstance(origin, str):
        origin_module, separator, line = origin.rpartition(":")
        if (separator and origin_module in DIAGNOSTIC_ORIGIN_MODULES
                and re.fullmatch(r"[1-9][0-9]{0,3}", line)):
            extra += f" origin={origin}"
    return f"workflow step failed at {step}{suffix}{extra}{inquiry_suffix}"


def _configure_startup_log(root: Path) -> Path:
    log_dir = root / "runtime" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / "INSO_V1.3.log"
    handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    handler.addFilter(_SafeRuntimeLogFilter())
    logger = logging.getLogger("inso.startup")
    logger.handlers.clear()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(logging.WARNING)
    logging.getLogger("src.launcher.backend").setLevel(logging.INFO)
    return path


def _show_error(message: str, title: str | None = None) -> None:
    title = title or "INSO LEO"
    try:
        tkinter.messagebox.showerror(title, message)
    except (tkinter.TclError, RuntimeError):
        if sys.platform == "win32":
            message_box = ctypes.windll.user32.MessageBoxW
            message_box.argtypes = (
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_uint,
            )
            message_box.restype = ctypes.c_int
            message_box(None, message, title, 0x10)


def main(*, guard_factory=None, backend_factory=None, diagnostics=None) -> int:
    log_path = None
    guard = None
    backend = None
    try:
        root = app_root()
        log_path = _configure_startup_log(root)
        parser = argparse.ArgumentParser(description="INSO V1 production launcher")
        parser.add_argument(
            "--mock", action="store_true", help="run GUI demo backend instead of production"
        )
        parser.add_argument(
            "--start-inquiry", action="store_true", help="start the existing inquiry workflow after GUI initialization"
        )
        parser.add_argument(
            "--safe-preview", action="store_true",
            help="render the dashboard only: no process service, mail, CDP or Start",
        )
        parser.add_argument(
            "--scoped-start", action="store_true",
            help="enable business Start inside the explicit controlled scope",
        )
        parser.add_argument("--scope-inquiries", default="", help="comma separated inquiry ids")
        parser.add_argument(
            "--scope-modules", default="inquiry",
            help="comma separated subset of inquiry,quotation,tp,notification",
        )
        parser.add_argument(
            "--scope-writes", default="",
            help="comma separated subset of google,inso,smtp; empty denies every write",
        )
        parser.add_argument(
            "--scope-approval", default="",
            help="Owner approval reference, required as soon as a write target is named",
        )
        args = parser.parse_args()

        # Owner order 2026-11-16: a plain launch is the FULL production program
        # again -- Start enabled, process services allowed, every module and
        # write target available exactly as configured.  The read-only mode is
        # kept behind an explicit --safe-preview, and --scoped-start still
        # narrows a run to named orders when the operator wants that.
        preview = bool(args.safe_preview) and not args.mock
        enforce_scope = bool(args.scoped_start) and not args.mock
        scope = None
        if enforce_scope:
            try:
                scope = parse_run_scope(
                    inquiry_ids=args.scope_inquiries,
                    modules=args.scope_modules,
                    write_targets=args.scope_writes,
                    approval=args.scope_approval,
                )
            except ScopeError as exc:
                logging.getLogger("inso.startup").error(
                    "Controlled start scope refused (%s)", exc.reason)
                _show_error(f"受控试运行范围无效：{exc.reason}")
                return 2
        if args.start_inquiry and preview:
            logging.getLogger("inso.startup").error(
                "Start requested under --safe-preview; refusing")
            _show_error("安全预览模式不执行任何业务，请去掉 --safe-preview。")
            return 2

        guard = (
            (guard_factory or SingleInstanceGuard)(name=PREVIEW_MUTEX_NAME)
            if guard_factory is None and preview
            else (guard_factory or SingleInstanceGuard)()
        )
        if not guard.acquire():
            if diagnostics is not None:
                diagnostics.request_exit("duplicate_instance")
            _show_error("INSO LEO 已在运行。")
            return 0
        backend = (
            MockBackend(cycle_seconds=12.0)
            if args.mock
            else backend_factory() if backend_factory else ProductionBackend(
                defer_local_view=True,
                run_scope=scope,
                enforce_scope=enforce_scope,
                preview_mode=preview,
            )
        )
        if not args.mock and hasattr(backend, "may_start_process_services"):
            # RFQ-021 P0-B: mail research opens IMAP and can send mail; it must
            # never start on a preview or outside an approved notification scope.
            if backend.may_start_process_services():
                backend.start_process_services()
        elif not args.mock and hasattr(backend, "start_process_services") and not preview:
            backend.start_process_services()
        app = (InsoDashboardApp(backend) if diagnostics is None
               else InsoDashboardApp(backend, diagnostics=diagnostics))
        if diagnostics is not None:
            diagnostics.gui_ready()
            if not diagnostics.healthy:
                _show_error("部分退出取证未能启用，请检查程序目录写入权限及 runtime/logs 中的诊断记录。")
        if args.start_inquiry:
            if getattr(backend, "local_view_loading", lambda: False)():
                app._start_on_ready = True
            else:
                backend.start()
        app.run()
        return 0
    except Exception as exc:  # noqa: BLE001 - windowed startup safety boundary
        if diagnostics is not None:
            diagnostics.exception("app_exception", type(exc), exc.__traceback__)
        logging.getLogger("inso.startup").error(
            "Application startup failed (%s)", type(exc).__name__
        )
        message = "INSO LEO 启动失败。"
        if log_path is not None:
            message += f"\n请查看本地日志：{log_path}"
        else:
            message += "\n应用目录不可写，请检查发布目录权限后重试。"
        _show_error(message)
        return 1
    finally:
        if backend is not None:
            try:
                backend.shutdown()
            except Exception as exc:  # noqa: BLE001 - cleanup boundary
                if diagnostics is not None:
                    diagnostics.exception("shutdown_exception", type(exc), exc.__traceback__)
                logging.getLogger("inso.startup").error(
                    "Backend shutdown failed (%s)", type(exc).__name__
                )
        if guard is not None:
            guard.release()


if __name__ == "__main__":
    from src.core import run_monitored

    sys.exit(run_monitored(lambda: main, app_root()))
