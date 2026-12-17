"""Production GUI adapter over the canonical Workflow and Research runtimes."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import uuid
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from time import monotonic

from src.core import bounded_browser_call
from src.core.app_paths import app_root, resolve_app_path, runtime_config_path
from src.gui.contracts import (
    DiagnosticSnapshot,
    GuiBackend,
    HealthItem,
    HealthReport,
    LogEntry,
    ManualOrderResult,
    Order,
    OrderStatus,
    RunSession,
    RunState,
    SiteLoginOutcome,
    SiteLoginReport,
    SiteLoginResult,
    SourceDetail,
    V12AlertCode,
    V12BusinessLabel,
    V12ReasonCode,
    WorkbenchSnapshot,
)
from src.gui.state import newest_orders, utc_now
from src.inso.duplicate_history import InsoDuplicateHistoryReader
from src.inso.purchase_writer import InsoPurchaseWriter, PlaywrightParentProductFields
from src.inso.session import SecurityViolation
from src.inso.write_safety import OwnerAuthorizedSaveAndSendGate
from src.launcher.purchase_completion import PurchaseCompletionActions
from src.launcher.run_scope import ExternalWritePolicy, ScopedInsoWriteGate, ScopeError
from src.research import ResearchInput, ResearchResult
from src.research.cdp_pages import (
    PageResourceAdmission,
    PageTargetCleanupError,
    PageTargetCreationUncertain,
    PageTargetOwnershipError,
    bind_page_admission,
    native_page_owner,
    new_background_page,
    page_owner,
)
from src.research.credentials import CoreLoginBridge
from src.research.ecb_fx import EcbDailyUsdRmbProvider
from src.research.excel_output import ResearchExcelOutput
from src.research.inso_history import INSO_SITE_ID
from src.research.runtime import (
    ResearchRuntimeConfigError,
    assess_readiness,
    build_research_service,
    load_runtime_config,
    probe_loopback_endpoint,
)
from src.research.site_login import AUTH_SESSION_STOP_REASONS
from src.research.source_contracts import ResearchSource, SourceOutcome
from src.sheets import WorksheetIdentity
from src.sheets.google_reader import GoogleSheetsRowReader
from src.sheets.google_writer import GoogleSheetsPurchaseStatusWriter
from src.workflow import (
    ResearchPreparationError,
    WorkflowPoller,
    WorkflowRuntime,
    WorkflowStateStore,
    WorkflowStatus,
    WorkflowWorker,
)
from src.workflow.dashboard_counts import read_dashboard_counts
from src.workflow.inso_query import run_inso_query
from src.workflow.purchase_follow_up import PurchaseFollowUp
from src.workflow.service import OrderResourceOwnershipError
from src.workflow.v12_contracts import (
    AlertType,
    BusinessState,
    DeliveryOutcome,  # noqa: F401 - compatibility injection seam
    EventType,
    NotificationCommand,
    NotificationKind,
    NotificationRecipient,
    PurchaseDraftResult,
    PurchaseOutcome,
    ReasonCode,
    WorkflowEvent,
)
from src.workflow.v12_duplicate import InsoDuplicateHistoryChecker
from src.workflow.v12_faults import FaultScope, V12Fault
from src.workflow.v12_smtp_transport import (  # noqa: F401 - legacy injection seam
    QQSMTPConfig,
    QQSMTPTransport,
)
from src.workflow.v12_store import (
    V12_SCHEMA_VERSION,
    V12DatabaseError,
    V12Store,
    migrate_v12,
)
from src.workflow.v13_follow_up_store import V13PurchaseFollowUpStore
from src.workflow.v13_integration import CombinedCycle, V13HoldStore, V13IntegratedCycle
from src.workflow.v13_price_store import ProcurementPriceStore
from src.workflow.v13_quotation import V13QuotationCycle, V13Stopped
from src.workflow.write_intents import SqliteWriteIntentJournal

from .browser_bootstrap import (
    BrowserBootstrapError,
    BrowserHandle,
    acquire_cdp_browser,
    park_shared_cdp,
)
from .diagnostics import log_purchase_login_failure, log_step
from .google_quote_update import (
    GoogleReadTargetUnavailable,
    build_v13_quotation_updater,
)
from .google_web import _chain_label as _failure_chain
from .google_web import _failure_stage as _failure_stage_label
from .google_web import _transport_stalled as _page_channel_stalled
from .google_web import build_google_web_service
from .inso_session import (
    InsoAuthenticationError,
    InsoResearchSession,
    InsoSessionGuard,
    InsoSessionOutcome,
    attach_inso_research_session,
)
from .manual_order import (
    CurrentQuotationStore,
    ManualRetryHolds,
    SingleRowReader,
    current_record,
    editable_value,
)
from .site_login_sweep import SiteSweepError, sweep_sites
from .v12_composition import (
    CoordinatorPurchaseDraftWriter,
    PlaywrightReadOnlySaveReconciler,
    ResearchExcelFactsProvider,
    SaveReconciliationTarget,
    V12ProductionAdapters,
    V12ProductionComposition,
    compose_v12_production,
)
from .v12_gui import read_startup_interruptions, read_v12_order_state
from .v13_integration import (
    notify_quotation,
    notify_quotation_model_difference,
    notify_runtime_fault,
    notify_website_issue,
    quotation_gui,
    quotation_location,
)
from .v13_quotation import (
    quotation_operation_scope,
    quotation_operations,
    settle_quotation_operations,
)

log = logging.getLogger(__name__)

#: The one mailbox an operational login alert goes to. Owner rule
#: (2026-10-01): the alert is for the person who can log back in, and for nobody
#: else -- it must not be added to the order-notification recipient list.
_LOGIN_ALERT_SENDER = "1069599116@qq.com"
_LOGIN_ALERT_RECIPIENT = "linan229@qq.com"

# Shared by the INSO query boundary and final source observer. Authenticated
# READ_EMPTY/READ_UNAVAILABLE are read failures, not authentication failures.
_INSO_AUTH_STOP_CODES = AUTH_SESSION_STOP_REASONS

#: How long one Browser/CDP outage must last before the Owner hears about it.
#: Measured from the outage's own start, never from a cycle count: inquiry and
#: quotation report different cycle ids, so two modules failing in the same
#: quarter hour used to look like two of the three "cycles" the threshold wants.
_BROWSER_BLOCK_NOTICE_AFTER = timedelta(minutes=45)

#: The pre-purchase ERP history query is its own incident. Recovery is narrowed
#: to this diagnostic; a generic INSO read (quotation/TP/Research) may clear the
#: generic INSO state but must never settle this one.
_PROCUREMENT_QUERY_FAULT = "INSO_INQUIRY_QUERY_WAITING_RECOVERY"

#: Reason recorded for a shared stop that carries no code of its own. It has to
#: satisfy the `[A-Z_]{1,64}` shape the notification review enforces. The old
#: fallback "V12_INTERNAL_FAILURE" did not (it has digits), so every unclassified
#: stop was silently un-mailable -- that is how the 2026-11-24 outage passed
#: without a single notice.
_UNCLASSIFIED_STOP_REASON = "INTERNAL_FAILURE_UNCLASSIFIED"

#: INSO session codes that mean "the ERP page or its CDP connection did not come
#: up", not "a human must finish a login". Produced by the session guard when it
#: cannot prove the shell; the site-deferral path already knows how to retry them.
_INSO_TRANSIENT_SESSION_CODES = frozenset({
    "LOGIN_PAGE_UNAVAILABLE", "AUTHENTICATED_SHELL_UNAVAILABLE", "BROWSER_TIMEOUT",
    "INSO_LOGIN_RETRY_EXHAUSTED", "INSO_LOGIN_UNVERIFIED",
})


def _is_transient_inso_session_failure(exc) -> bool:
    """Whether this fault is an INSO page/connection failure rather than a challenge.

    On 2026-11-24 a quotation read hit `InsoAuthenticationError(
    AUTHENTICATED_SHELL_UNAVAILABLE)`; the module boundary treated every
    SecurityViolation as a shared stop, so the program sat dead for 25 hours over a
    page that simply had not loaded. Only a real challenge or a rejected credential
    is worth stopping everything for.
    """

    cursor, seen = exc, set()
    while cursor is not None and id(cursor) not in seen:
        seen.add(id(cursor))
        if (isinstance(cursor, InsoAuthenticationError)
                and getattr(cursor, "reason_code", "") in _INSO_TRANSIENT_SESSION_CODES):
            return True
        cursor = cursor.__cause__ or cursor.__context__
    return False


def _classified_stop_reason(exc) -> str:
    """A shared stop's code, chosen so the notification review can accept it.

    Prefers the real code from the cause chain (wrappers such as
    "V13_INTERNAL_FAILURE" are skipped because of their digits), and otherwise says
    plainly that the failure is unclassified.
    """

    cursor, seen = exc, set()
    while cursor is not None and id(cursor) not in seen:
        seen.add(id(cursor))
        for attribute in ("reason", "reason_code"):
            value = getattr(cursor, attribute, None)
            if isinstance(value, str) and re.fullmatch(r"[A-Z_]{1,64}", value):
                return value
        cursor = cursor.__cause__ or cursor.__context__
    return _UNCLASSIFIED_STOP_REASON


class ProductionConfigurationError(RuntimeError):
    """Safe startup failure for missing local production configuration."""


def _login_alert_body(stop_reason: str) -> str:
    """The alert's plain text: what stopped, and what to do about it."""

    # Keep only closed status hints; never copy raw source remarks.
    if "台账" in stop_reason or stop_reason == "WORKFLOW_LEDGER_UNAVAILABLE":
        return "情况：本机订单台账不可用，相关业务已暂停。\n处理：请检查本机台账和运行提示；不要重发采购单。"
    if stop_reason in {_UNCLASSIFIED_STOP_REASON, "V12_INTERNAL_FAILURE", "V13_INTERNAL_FAILURE",
                       "QUOTE_INPUT_CONFIGURATION_REQUIRED",
                       "SHEETS_SCHEMA_UNAVAILABLE"}:
        return "情况：本机配置、表格结构或处理结果尚未确认，相关业务已暂停。\n处理：请核对程序提示；不能据此判断网站登录失效。"
    if any(token in stop_reason for token in ("全局", "基础设施", "台账", "GLOBAL_STOP")):
        return ("情况：询价因运行异常停止。\n"
            "处理：检查网络、授权和程序订单详情，确认后点击“开始询价”；不要直接重发采购单。")
    labels = (("IC.NET", "IC.net"), ("IC_NET", "IC.net"), ("INSO", "INSO"),
        ("英索", "INSO"), ("立创", "立创"), ("LCSC", "立创"),
        ("华强", "华强"), ("HQEW", "华强"), ("FINDCHIPS", "Findchips"), ("BOM.AI", "Bom.Ai"))
    sites = list(dict.fromkeys(label for token, label in labels if token in stop_reason.upper()))
    hint = ("、".join(sites) or "网站") + "需要重新登录或人工验证。"
    return (f"情况：询价已停止，{hint}\n"
        "处理：在程序使用的Chrome中完成登录或验证，再点击“开始询价”。\n"
        "也可点击“一键登录所有网站”检查登录状态。")



class _Observer:
    """Track actual Research attempts and surface interactive challenges."""

    #: Every wording a source uses when what failed is the *session*, not the
    #: result. Login failures propagate to the canonical recovery boundary;
    #: short outages retain polling and never become a missing-price result.
    #: These are exactly the
    #: phrases ``research.aggregation._failure_reason`` renders, plus the English
    #: challenge words, and nothing else -- a parse failure must not stop a run.
    _HUMAN_ACTION_MARKERS = (
        "需要人工验证",
        "账号或密码被站点拒绝",
        "没有可用的登录凭据",
        "站点登录表单已变化",
        "登录前选项未能勾选",
        "登录不可用",
        "captcha",
        "otp",
        "设备验证",
    )

    def __init__(self, service, seen, manual_review, prepare=None):
        self.service = service
        self.seen = seen
        self.manual_review = manual_review
        self.prepare = prepare

    def _prepare(self, item):
        self.seen(item.inquiry_id)
        if self.prepare is not None:
            try:
                self.prepare()
            except BrowserBootstrapError as exc:
                raise ResearchPreparationError(
                    "CDP browser requires manual handling"
                ) from exc
    def begin_detailed(self, item, *, now=None):
        self._prepare(item)
        return self.service.begin_detailed(item, now=now)

    def execute(self, item: ResearchInput) -> ResearchResult:
        self._prepare(item)
        return self.review_result(self.service.execute(item))

    def review_result(self, result):
        for detail in (result.remarks or "").split("；"):
            remarks = detail.casefold()
            if not any(marker in remarks for marker in self._HUMAN_ACTION_MARKERS):
                continue
            self.manual_review(result.inquiry_id, detail)
            # Do not let a partial result route into notification/purchase or
            # consume this inquiry. Existing queue release makes it resumable.
            if "ic.net" in remarks or "inso" in remarks or "英索" in remarks:
                raise V12Fault(FaultScope.GLOBAL_STOP if "inso" in remarks or "英索" in remarks
                    else FaultScope.V12_PAUSE, "INSO_AUTHENTICATION_REQUIRED"
                    if "inso" in remarks or "英索" in remarks else "IC_NET_UNAVAILABLE")
        return result


class _LivePurchaseDraftWriter:
    """Create only an unsaved V1.2 draft in the verified INSO session.

    Nothing here opens a browser page: the AI录单 panel and the 采购临时询价
    window are dialogs on the verified INSO home page. Owner rule (2026-09-30):
    every order must leave that home page entered through 业务询价 with nothing
    open, because the ERP otherwise carries the previous order's form into the
    next one -- which is how one order ended up selecting two purchasers.

    ``session_guard_factory`` is what keeps a dead login from being reported as
    a missing control. It is consulted before the ERP is touched and again after
    a draft failure for diagnosis. A restored session cannot prove whether the
    prior hand-off occurred, so the draft is not replayed.
    """

    def __init__(self, access, *, session_guard_factory=None, entry_guard_factory=None, login_problem=None,
                 store: V12Store | None = None, observe=None, write_policy=None) -> None:
        self._access = access
        self._session_guard_factory = session_guard_factory
        self._entry_guard_factory = entry_guard_factory
        self._login_problem = login_problem
        self._store = store
        self._observe = observe
        self._write_policy = write_policy

    def _purchase_write_gate(self):
        """Existing Owner exception, narrowed to the approved scope when enforced."""
        if self._store is None:
            return None
        gate = OwnerAuthorizedSaveAndSendGate()
        if self._write_policy is None or not self._write_policy.enforced:
            return gate
        return ScopedInsoWriteGate(gate, self._write_policy, "inso")

    def _guard(self):
        if self._session_guard_factory is None:
            return None
        try:
            return self._session_guard_factory()
        except Exception as exc:
            log_step("purchase-guard-create", cause=exc)
            # No guard is the pre-existing behaviour, so a launcher that cannot
            # build one must keep working exactly as it did before.
            log.warning("the INSO session guard could not be prepared", exc_info=True)
            return None

    def prepare(self, command):
        if self._observe is not None:
            self._observe("inquiry", "采购草稿与提交安全核验", site="INSO", order_ref=command.inquiry_id)
        # A failed handoff must never fall back to preparing a draft on the old page.
        if self._entry_guard_factory is not None:
            try:
                guard = self._entry_guard_factory()
                if guard is None:
                    raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_PURCHASE_ENTRY_GUARD_MISSING")
                status = guard.ensure_authenticated(force_login=True)
            except V12Fault:
                raise
            except PageTargetCleanupError as exc:
                raise V12Fault(FaultScope.GLOBAL_STOP, exc.reason) from exc
            except Exception as exc:
                raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_PURCHASE_ENTRY_FAILED") from exc
            if status.outcome not in {InsoSessionOutcome.AUTHENTICATED, InsoSessionOutcome.RESTORED}:
                if status.reason_code == "MANUAL_VERIFICATION_REQUIRED":
                    return self._session_stale(command, status, phase="before")
                reason = {
                    "CREDENTIAL_REJECTED": "INSO_PURCHASE_ENTRY_CREDENTIAL_REJECTED",
                    "AUTHENTICATED_SHELL_UNAVAILABLE": "INSO_PURCHASE_ENTRY_SHELL_UNVERIFIED",
                }.get(status.reason_code, "INSO_PURCHASE_ENTRY_AUTH_UNCONFIRMED")
                log_purchase_login_failure("before", status.reason_code, inquiry_id=command.inquiry_id)
                raise V12Fault(FaultScope.GLOBAL_STOP, reason)
        elif (guard := self._guard()) is not None:
            # Owner rule (2026-10-01): every INSO entry opens the ERP again and
            # re-establishes the login, because the session does not survive
            # between workflow steps and no cheaper signal about it can be
            # trusted. Doing it here also means a login that is already gone is
            # never discovered halfway through building a draft.
            status = guard.ensure_authenticated(force_login=True)
            if status.outcome is InsoSessionOutcome.DEAD:
                return self._session_stale(command, status, phase="before")
        try:
            result = self._prepare_once(command)
        except Exception as exc:
            log_step("purchase-prepare", cause=exc, inquiry_id=command.inquiry_id)
            raise
        if guard is None or result.outcome is not PurchaseOutcome.VALIDATION_FAILED:
            return result
        # Diagnose the current session without replaying a possibly handed-off row.
        # The first authentication re-leases the session and invalidates the
        # old guard's captured lease. Diagnose against the current session.
        guard = self._guard()
        if guard is None:
            return result
        status = guard.ensure_authenticated()
        if status.outcome is not InsoSessionOutcome.RESTORED:
            if status.outcome is InsoSessionOutcome.DEAD:
                self._session_stale(command, status, phase="after")  # Preserve original failure.
            return result
        # Authentication recovery does not prove the prior hand-off did not happen.
        log.warning("the INSO session was restored; preserving the draft failure without retry")
        return result

    def _session_stale(self, command, status, *, phase):
        """Report an unrecoverable login loss as itself, not as a lost control."""

        log_purchase_login_failure(phase, status.reason_code, inquiry_id=command.inquiry_id)
        log.warning(
            "the INSO session expired and could not be restored (%s)",
            status.reason_code,
        )
        if self._login_problem is not None:
            self._login_problem(command.inquiry_id, "INSO：" + (status.reason_code or "登录不可用"))
        return PurchaseDraftResult(
            command_id=command.command_id,
            outcome=PurchaseOutcome.VALIDATION_FAILED,
            completed_at=utc_now(),
            reason_code=ReasonCode.SESSION_STALE,
        )

    def _prepare_once(self, command):
        access = self._access()
        try:
            return self._prepare_on_page(command, access)
        finally:
            if (self._store is not None
                    and any(event.event_type is EventType.SAVE_DISPATCH_ARMED
                            for event in self._store.event_history(command.inquiry_id))
                    and self._store.purchase_state(command.inquiry_id) is PurchaseOutcome.SAVED):
                try:
                    access.close_owned_operation_tab()
                except (sqlite3.Error, V12DatabaseError):
                    raise
                except Exception as exc:  # noqa: BLE001 - cleanup must not replay a dispatched row
                    log_step("owned-tab-cleanup", cause=exc)

    def _prepare_on_page(self, command, access):
        with access.operation_page() as form:
            writer = InsoPurchaseWriter(
                form_page=form,
                gate=self._purchase_write_gate(),
            )
            # A crashed or interrupted run can skip the close below, so the
            # surface is also cleared here, before this order touches the form.
            if not writer.dismiss_order_surface():
                log.warning("an earlier order left the INSO 业务询价 surface open")
                # The same reason code the row read-back failures use, so the
                # step is what tells this apart from a draft that died later.
                log_step("dismiss-surface")
                return PurchaseDraftResult(
                    command_id=command.command_id,
                    outcome=PurchaseOutcome.VALIDATION_FAILED,
                    completed_at=utc_now(),
                    reason_code=ReasonCode.CONTROL_NOT_FOUND,
                )
            try:
                baseline = None
                if self._store is not None:
                    try:
                        baseline = PlaywrightReadOnlySaveReconciler.submission_baseline(
                            form.shell_frame, command.mpn,
                        )
                    except Exception as exc:  # noqa: BLE001 - incomplete baseline forbids submission
                        log_step("submission-baseline", cause=exc)
                        return PurchaseDraftResult(
                            command.command_id, PurchaseOutcome.VALIDATION_FAILED,
                            utc_now(), reason_code=ReasonCode.RECONCILIATION_UNREADABLE,
                        )
                result = CoordinatorPurchaseDraftWriter(
                    actions=writer,
                    parent_fields=PlaywrightParentProductFields(form),
                ).prepare(command)
                if self._store is not None and result.outcome is PurchaseOutcome.AI_RECOGNIZED:
                    result = self._submit_validated(command, result, writer, form, access, baseline)
                return result
            finally:
                try:
                    if not writer.dismiss_order_surface():
                        log_step("surface-left-open")
                except (sqlite3.Error, V12DatabaseError):
                    raise
                except Exception as exc:  # noqa: BLE001 - retain the durable submission result
                    log_step("surface-cleanup", cause=exc)

    def _submit_validated(self, command, result, writer, form, access, baseline):
        """Connect the existing draft, durable dispatch and read-only upper query."""
        self._store.set_purchase_state(
            command.inquiry_id, command.command_id, PurchaseOutcome.AI_RECOGNIZED,
            at=result.completed_at,
        )
        submitted_at = utc_now()
        try:
            writer.save_and_send(self._store, command.inquiry_id, at=submitted_at)
            form.page.wait_for_timeout(5000)
        except Exception as exc:
            log_step("save-and-send-unconfirmed", cause=exc)
            if isinstance(exc, (sqlite3.Error, V12DatabaseError)):
                raise
            if self._store.purchase_state(command.inquiry_id) is PurchaseOutcome.AI_RECOGNIZED:
                return replace(result, outcome=PurchaseOutcome.VALIDATION_FAILED,
                    reason_code=ReasonCode.CONTROL_NOT_FOUND, completed_at=utc_now())
        try:
            writer.dismiss_order_surface()
        except Exception:  # noqa: BLE001 - after dispatch, never repeat the click
            outcome = self._store.mark_submit_unconfirmed(command.inquiry_id, at=utc_now())
            return replace(result, outcome=outcome, completed_at=utc_now(),
                reason_code=ReasonCode.SAVE_OUTCOME_UNKNOWN)
        target = SaveReconciliationTarget(
            command.mpn, command.brand, command.quantity, submitted_at, baseline,
        )
        reconciler = PlaywrightReadOnlySaveReconciler(
            operation_access=access,
            target_for_inquiry=lambda inquiry_id: target if inquiry_id == command.inquiry_id else None,
        )
        outcome = self._store.reconcile_unknown_save(
            command.inquiry_id, reconciler, at=utc_now(),
        )
        return replace(
            result, outcome=outcome, completed_at=utc_now(),
            reason_code=None if outcome is PurchaseOutcome.SAVED else ReasonCode.SAVE_OUTCOME_UNKNOWN,
        )


class _PreparedDuplicateChecker:
    """Prepare the verified INSO session before the V1.2 duplicate lookup.

    Reuse the lower-history reader. Query failures get at most three fresh-tab
    retries after interruptible waits; authentication failures preserve their
    page and propagate to the shared website-recovery policy.
    """

    def __init__(self, checker, prepare=None, *, begin_inquiry=None, reset=None, wait=None,
                 on_success=lambda: None) -> None:
        self._checker = checker
        self._prepare = prepare
        self._begin_inquiry = begin_inquiry
        self._reset = reset
        self._wait = wait
        self._on_success = on_success

    def check(self, inquiry_id, mpn, quantity, *, at):
        if self._begin_inquiry is not None:
            self._begin_inquiry(inquiry_id)
        def prepare():
            if self._begin_inquiry is not None:
                self._begin_inquiry(inquiry_id)
            if self._prepare is not None:
                try:
                    self._prepare()
                except BrowserBootstrapError as exc:
                    raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_AUTHENTICATION_REQUIRED") from exc

        def operation():
            try:
                return self._checker.check(inquiry_id, mpn, quantity, at=at)
            except (sqlite3.Error, V12DatabaseError, V12Fault, InsoAuthenticationError):
                raise
            except Exception:
                if self._wait is None:
                    raise
                return None

        if self._wait is None:
            prepare()
            return operation()
        result = run_inso_query(
            operation, prepare=prepare,
            succeeded=lambda result: result is not None and result.outcome.value == "CONFIRMED",
            reset=self._reset or (lambda: None), wait=self._wait,
        )
        self._on_success()
        return result


def _api_permission_fault(exc):
    """A rejected credential/permission/document on the Sheets API."""
    status = getattr(getattr(exc, "resp", None), "status", None)
    return type(status) is int and status in {401, 403, 404}


def _fault_detail(exc, limit=3):
    """The typed reason chain behind a fault, for the log line only."""
    parts, seen, current = [], set(), exc
    while current is not None and id(current) not in seen and len(parts) < limit:
        seen.add(id(current))
        try:
            reason = str(current).strip().splitlines()[0][:80]
        except Exception:  # noqa: BLE001 - a broken __str__ must not hide the fault
            reason = ""
        parts.append(f"{type(current).__name__}({reason})" if reason else type(current).__name__)
        current = current.__cause__ or current.__context__
    return " <- ".join(parts)


#: Internal workflow sentinels that the task centre must never show raw. The
#: stored value stays untouched (routing and retry logic compare it verbatim);
#: only the Owner-facing projection is translated, and it names the blocked
#: business, the cause and what happens next.
_OPERATOR_REMARKS = {
    "Research preparation requires manual handling":
        "询价采购受阻：采购前 ERP 采购历史查询未完成，本单仍在队列；"
        "程序会自动重试，查重通过前不会提交采购。原因与处理见“异常与通知”。",
    "NO_MATCHING_PRODUCT": "调研无报价（未发采购）",
    "SOURCE_UNAVAILABLE": "调研来源暂不可用，等待重试（未发采购）",
    "RETRYABLE_FAILURE": "调研暂时失败，等待重试（未发采购）",
    "RESEARCH_SOURCE_FAILURE": "调研来源失败，等待重试（未发采购）",
}


def _operator_remark(value):
    if not isinstance(value, str) or not value:
        return value or ""
    return _OPERATOR_REMARKS.get(value, value)


#: Manual order actions and what they actually need (RFQ-021-R3 P0-C):
#: the module that must be enabled and every external write family they reach.
#: ``edit`` writes a Google cell, ``purchase`` reruns a flow that ends in a
#: status write, so both need more than "the order is in scope".
_ACTION_MODULE = {"quotation": "quotation", "tp": "tp", "purchase": "inquiry"}
_ACTION_WRITES = {
    "edit": ("google",),
    "purchase": ("inso", "google"),
    "quotation": ("google",),
    "tp": ("google",),
}


def _website_failure(exc):
    """Identify a failed dependency without treating local data errors as outages."""
    from .market_continuation import MarketContinuationFault
    if (isinstance(exc, MarketContinuationFault) and exc.source is not None
            and exc.fault.scope.value in {"site_defer", "failed"}):
        return {"ic.net": "IC.net", "findchips": "Findchips", "hqew": "华强",
                "lcsc": "立创", "bom.ai": "正能量", "inso": "INSO"}.get(exc.source.value)
    chain, seen = [], set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        chain.append(exc)
        exc = exc.__cause__ or exc.__context__
    if any(isinstance(e, (sqlite3.Error, V12DatabaseError, ProductionConfigurationError)) for e in chain):
        return None
    if any(isinstance(e, PageTargetCleanupError) for e in chain):
        return "Browser/CDP"
    reasons = {getattr(e, "reason", "") for e in chain}
    if reasons & {"SHEETS_SCHEMA_UNAVAILABLE", "QUOTE_INPUT_LOCATION_INVALID",
                  "QUOTE_INPUT_LOCATION_BINDING_MISMATCH", "QUOTE_INPUT_METADATA_INVALID",
                  "GOOGLE_WRITE_SETTLEMENT_UNCONFIRMED", "GOOGLE_SCRIPT_SETTLEMENT_UNCONFIRMED",
                  "GOOGLE_TAB_IDENTITY_UNCONFIRMED", "GOOGLE_DOWNLOAD_CANCEL_UNCONFIRMED",
                  "GOOGLE_DOWNLOAD_CLEANUP_UNCONFIRMED", "GOOGLE_DOWNLOAD_FAILURE_UNCLASSIFIED"}:
        return None
    if ("INSO_AUTHENTICATION_REQUIRED" in reasons or "INSO_QUERY_RETRIES_EXHAUSTED" in reasons
            or any(isinstance(e, InsoAuthenticationError) for e in chain)):
        return "INSO"
    from src.sheets.google_reader import (
        TEMPORARY_READ_NETWORK_CODES,
        TRANSIENT_TLS_READ_ERRORS,
        GoogleSheetsReadError,
    )
    read_error = any(isinstance(e, GoogleSheetsReadError) for e in chain)
    if read_error:
        from ssl import SSLError
        for item in chain:
            # A TLS session the route tore down mid-read is a dropped connection,
            # not a certificate verdict: it keeps the bounded isolated retry.
            if isinstance(item, TRANSIENT_TLS_READ_ERRORS):
                continue
            if isinstance(item, SSLError):
                return None
            if type(item).__module__.startswith("playwright") and type(item).__name__ != "TimeoutError":
                codes = re.findall(r"net::(ERR_[A-Z_]+)", str(item))
                if not codes or any(code not in TEMPORARY_READ_NETWORK_CODES for code in codes):
                    return None  # A nested certificate/unknown failure wins over generic wrappers.
    explicit_google = reasons & {"SHEETS_AUTH_UNAVAILABLE", "GOOGLE_SHEETS_UNAVAILABLE",
                                 "GOOGLE_AUTHENTICATION_REQUIRED", "GOOGLE_SPREADSHEET_UNAVAILABLE",
                                 "GOOGLE_SHEET_UNCONFIRMED", "QUOTE_INPUT_METADATA_UNAVAILABLE"}
    if read_error and ("GOOGLE_AUTHORIZATION_REQUIRED" in reasons
                       or any(_api_permission_fault(item) for item in chain)):
        # A rejected credential/permission on a READ is an accurate, human-actionable
        # Google Sheets condition: it must not present as a Google-wide outage, and
        # it must not crash the whole run. The shared deferral owns the single
        # notice and the bounded three-hour escalation.
        return "Google Sheets"
    if read_error and not explicit_google:
        from src.workflow.v13_integration import is_isolated_source_read_error
        if not is_isolated_source_read_error(chain[0]):
            return None  # Invalid/certificate/unknown reads are not an outage.
    if (explicit_google or "SHEETS_READ_UNAVAILABLE" in reasons
            or read_error or any(type(e).__name__ == "GoogleReadTargetUnavailable" for e in chain)):
        return "Google Sheets"
    if "IC_NET_UNAVAILABLE" in reasons:
        return "IC.net"
    if "V13_FX_UNAVAILABLE" in reasons:
        return "汇率网站"
    if (reasons & {"CDP_SESSION_UNAVAILABLE", "CDP_RECONNECT_EXHAUSTED",
                   "CDP_PAGE_OWNERSHIP_UNCONFIRMED", "CDP_PAGE_CREATION_UNCONFIRMED",
                   "CDP_PAGE_CLEANUP_UNCONFIRMED",
                   "GOOGLE_OPERATION_NOT_CLOSED", "INSO_OPERATION_NOT_CLOSED"}
            or any(isinstance(e, BrowserBootstrapError) for e in chain)):
        return "Browser/CDP"
    return None


from .research_budget import ResearchBudget, foreground_resources


def _google_identity_stage(exc):
    """Locate the guard in the matching build without logging paths or page data."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, V12Fault) and exc.reason == "GOOGLE_TAB_IDENTITY_UNCONFIRMED":
            frame = exc.__traceback__
            while frame and frame.tb_next:
                frame = frame.tb_next
            if frame:
                module = frame.tb_frame.f_globals.get("__name__")
                for name in ("google_quote_update", "google_web", "backend"):
                    if module == "src.launcher." + name:
                        return f"{name.replace('_', '-')}-{frame.tb_lineno}"
        exc = exc.__cause__ or exc.__context__
    return ""


class ProductionBackend(GuiBackend):
    """Own one GUI run session and stop it only at safe Workflow boundaries."""

    def __init__(
        self, config_path=None, production_config_path=None, *, cdp_probe=None,
        root=None, browser_acquirer=acquire_cdp_browser,
        v12_adapters: V12ProductionAdapters | None = None,
        defer_local_view: bool = False,
        inquiry_ids: frozenset[str] | None = None,
        market_actor_factory=None,
        run_scope=None,
        enforce_scope: bool = False,
        preview_mode: bool = False,
    ):
        self.root = Path(root) if root is not None else app_root()
        self._inquiry_scope = inquiry_ids
        # RFQ-021 P0-A: the launcher passes a RunScope, not `inquiry_ids`. Without
        # this binding `compose_v12_production` receives None and the run would
        # process every order while claiming to be scoped.
        if run_scope is not None:
            if self._inquiry_scope is None:
                self._inquiry_scope = run_scope.inquiry_ids
            elif frozenset(self._inquiry_scope) != frozenset(run_scope.inquiry_ids):
                # Two different order sets cannot both be "the scope"; refuse
                # rather than silently pick one.
                raise ScopeError("SCOPE_INQUIRY_IDS_CONFLICT")
        # RFQ-021: a packaged release never starts without an explicit scope,
        # and it can render a read-only preview without any process service.
        self._run_scope = run_scope
        self._enforce_scope = bool(enforce_scope)
        self._preview_mode = bool(preview_mode)
        self._write_policy = ExternalWritePolicy(run_scope, enforced=self._enforce_scope)
        self.config_path = Path(config_path) if config_path is not None else runtime_config_path("research.json", root=self.root)
        self.production_path = Path(production_config_path) if production_config_path is not None else runtime_config_path("production.json", root=self.root)
        self.cdp_probe = cdp_probe
        self._browser_acquirer = browser_acquirer
        self._page_admission = PageResourceAdmission(write_policy=self._write_policy)
        self._background_research_budget = ResearchBudget()
        self._mail_research_service = None
        self._mail_research_prepared = None
        self._mail_prepare_phase = "NOT_STARTED"
        self._mail_initial_start_consumed = False
        self._mail_initial_quiescence_lost = False
        self._mail_start_retry_lock = threading.RLock()
        self._mail_phase_lock = threading.Lock()
        self._closing_intent = threading.Event()
        self._mail_start_retry_thread = None
        self._mail_start_retry_at = 0.0
        self._mail_start_busy_log_at = 0.0
        self._mail_start_failed = False
        from src.workflow.mail_research import InquiryCatalog
        self._research_catalog = InquiryCatalog()
        self._browser_handle: BrowserHandle | None = None
        self._inso_session: InsoResearchSession | None = None
        self._inso_cdp_url: str | None = None
        self._inso_guard: tuple[object, InsoSessionGuard] | None = None
        self._research_ready = False
        self._research_cycle_drained = True
        self._research_acquire_failure = None
        self._research_gate = threading.Lock()
        self._lock = threading.RLock()
        self._manual_condition = threading.Condition(self._lock)
        self._manual_request = None
        self._manual_busy = False
        self._manual_result = None
        self._manual_reader = self._manual_write_service = self._manual_quote = None
        self._manual_page_service = None
        self._tp = None  # opt-in only; ordinary V1.4 composition is unchanged
        self._module_runtime = None
        self._module_execute = None
        self._market_actor_factory = market_actor_factory
        self._market_actors = None
        self._continuation_pump = None
        self._continuation_reader = None
        self._quotation_factory = None
        self._module_failures = {}
        self._module_pause_requested = None
        self._module_contexts = []
        from .operation_progress import OperationProgress
        self._operation_progress = OperationProgress()
        from .source_status import SourceStatusProjection
        self._source_projection = SourceStatusProjection()
        self._quotation_unknown_ids = frozenset()
        self._source_overrides = {}
        self._v13_states = {}
        self._v13_unbound = {}
        self._combined = None
        self._v13_ledger_ready = False
        self._v13_enabled = False
        self._stop = threading.Event()
        self._drain_due_on_stop = threading.Event()
        self._poll_gate = threading.Lock()
        self._poll_idle = threading.Event()
        self._poll_idle.set()
        self._thread = None
        self._closed = False
        self._run_id = None
        self._runtime_stop_reason = None
        self._owner_stop_requested = False
        self._cycle_id = None
        self._state = RunState.STOPPED
        self._started = self._stopped = self._last_poll = None
        self._next_poll_at = None
        self._site_outages = {}
        self._site_manual_wait = set()
        # Shared-CDP attachment health for the Google transport: a stalled page
        # channel is repaired once per poll by dropping only our own client.
        self._google_stall_at: datetime | None = None
        self._google_reattached_at: float | None = None
        self._web_attach_args = None
        # Wall-clock first-fault time per site/reason.  The outage clock above is
        # monotonic and cannot be shown to the Owner or survive a restart.
        self._site_fault_since: dict[str, datetime] = {}
        # RFQ-027: the pre-purchase ERP history query is its own fault.  It is
        # recorded here, not inferred from the INSO outage clock, because a
        # successful quotation read is not evidence that this query recovered.
        # Keeping a separate start is also what makes the 45-minute owner notice
        # measure the real blockage instead of the last unrelated INSO deferral.
        self._inquiry_query_blocked_at: datetime | None = None
        self._fault_first_seen: dict[str, datetime] = {}
        self._fault_last_seen: dict[str, datetime] = {}
        self._fault_counts: dict[str, int] = {}
        self._faults: tuple = ()
        self._faults_hydrated = False
        self._keepalive_protected_targets = set()
        self._idle_empty_polls = 0
        self._idle_login_since = utc_now()
        self._row_cooldown_until = None
        self._row_loan_ready = False
        self._inquiries = []
        self._poll_inquiries = set()
        self._poll_quotation_completed = set()
        self._dashboard_counts = None
        self._results = ()
        self._history = ()
        self._view_intake_times = {}
        self._history_fingerprint = None
        self._startup_interruptions = {}
        self._store = None
        self._v12_store = None
        self._purchase_completion = None
        self._active_inso_inquiry = None
        self._v12_adapters = v12_adapters
        self._v12_composition: V12ProductionComposition | None = None
        self._excel = None
        self._manual_inquiries = set()
        self._login_alert_run_id: str | None = None
        self._login_all_thread: threading.Thread | None = None
        self._login_all_report: SiteLoginReport | None = None
        self._login_all_callbacks = []
        self._order_mail_thread = None
        self._order_mail_report = None
        self._order_mail_stage = None
        self._order_notifications = None
        self._logs = []
        self._status_callbacks = []
        self._log_callbacks = []
        self._health = HealthReport(
            tuple(HealthItem(n, "未知", "尚未检查") for n in self._components()),
            "需要人工处理",
        )
        from .workbench_snapshot import RuntimeObservation
        self._observation = RuntimeObservation()
        self._view_gate = threading.Lock()
        self._snapshot_lock = threading.Lock()
        self._view_last_refresh = 0.0
        self._view_state_cache = {}
        self._view_dirty = set()
        self._view_snapshot = WorkbenchSnapshot(0, self.get_status(), self._health)
        self._view_loading = defer_local_view
        self._local_view_thread = None
        if defer_local_view:
            # One-shot local I/O only; no browser/business work or permanent UI worker.
            self._local_view_thread = threading.Thread(target=self._load_local_view,
                name="local-history-loader")
            self._local_view_thread.start()
        else:
            self._load_local_view()

    def start_process_services(self):
        """Start before business workers, serialized with process shutdown."""
        if not self.may_start_process_services():
            # Preview, or a scope with no authorised mail: never open IMAP or
            # SMTP on the strength of "the launcher called it anyway".
            return
        with self._mail_start_retry_lock:
            with self._lock:
                if (self._closed or self._closing_intent.is_set() or self._mail_initial_start_consumed
                        or self._mail_initial_quiescence_lost or self._mail_research_service is not None
                        or self._thread is not None and self._thread.is_alive()):
                    return
                self._mail_initial_start_consumed = True
            local = self._local_view_thread
            if local is not None:
                local.join()
            if self._closing_intent.is_set():
                return
            try:
                from .mail_research_composition import build_mail_research
                self._mail_research_service = build_mail_research(self)
                if not self._closing_intent.is_set():
                    self._mail_research_service.start()
            except Exception as error:  # noqa: BLE001 - isolate independent service startup
                self._mail_start_failed = (self._mail_research_service is not None
                                           or self._mail_research_prepared is not None
                                           or self._mail_prepare_phase == "CONFIG")
                self._mail_start_retry_at = monotonic()+60
                self._append_log("WARNING", "独立邮件调研尚未就绪，请检查本地配置和授权提示。")
                log.warning("Independent mail research startup unavailable; class=%s", type(error).__name__)

    def retry_failed_process_service(self):
        """Retry a pristine config read, completed preparation, or a drained owner."""
        if not self.may_start_process_services():
            return
        with self._lock:
            service = self._mail_research_service
            prior = self._mail_start_retry_thread
            if (self._closed or self._closing_intent.is_set() or not self._mail_start_failed
                    or (service is None and self._mail_research_prepared is None
                        and (self._mail_prepare_phase != "CONFIG" or self._mail_initial_quiescence_lost))
                    or monotonic() < self._mail_start_retry_at
                    or prior is not None and prior.is_alive()):
                return
            self._mail_start_retry_at = monotonic()+60
            def retry(service=service):
                with self._mail_start_retry_lock:
                    with self._lock:
                        if self._closed or self._closing_intent.is_set() or self._mail_research_service is not service:
                            return
                        if (service is None and self._mail_research_prepared is None
                                and (self._mail_prepare_phase != "CONFIG" or self._mail_initial_quiescence_lost)):
                            return
                    try:
                        if self._mail_research_prepared is not None:
                            from .mail_research_composition import (
                                verify_prepared_configuration,
                            )
                            verify_prepared_configuration(self)
                        if service is None:
                            from .mail_research_composition import build_mail_research
                            # A prepared tuple avoids all migration. A CONFIG-only
                            # failure may retry only before any business owner starts.
                            service = build_mail_research(self)
                            with self._lock:
                                self._mail_research_service = service
                        else:
                            if any(thread.ident is None or thread.is_alive() for thread in service.threads):
                                return  # An uncertain former owner is never replaced.
                            service.threads.clear()
                            service.stop_event.clear()
                            service.wake.clear()
                        if self._closing_intent.is_set():
                            service.stop_event.set()
                            return
                        service.start()
                    except Exception as error:  # noqa: BLE001 - isolated retry boundary
                        if self._mail_research_prepared is None and self._mail_prepare_phase != "CONFIG":
                            self._mail_start_failed = False  # DB state is uncertain; never auto-repeat.
                        if type(error) is ValueError and str(error) == "MAIL_RESEARCH_CONFIG_CHANGED_RESTART_REQUIRED":
                            self._append_log("WARNING", "独立调研配置已变更，请正常退出并重新启动程序。")
                        log.warning("Independent mail research retry unavailable; class=%s", type(error).__name__)
                        return
                    with self._lock:
                        self._mail_start_failed = False
            thread = threading.Thread(target=retry, name="mail-research-start-retry")
            self._mail_start_retry_thread = thread
            try:
                thread.start()
            except RuntimeError:
                self._mail_start_retry_thread = None

    def _remember_detailed_report(self, order, result, now):
        if self._mail_research_service is not None:
            try:
                self._mail_research_service.remember_report(order, result, now)
            except Exception:  # noqa: BLE001 - optional cache cannot affect TP business result
                log.warning("Detailed report cache unavailable; TP result preserved")

    def _supplement_delivery_guard(self, command, *, at=None, clock=None):
        """Bounded change token for the original order, without holding a transaction."""
        from time import monotonic

        if self._v12_store is None or self._store is None:
            raise ValueError("SUPPLEMENT_GUARD_UNAVAILABLE")
        connection = sqlite3.connect(self._v12_store.database_path.resolve().as_uri()+"?mode=ro",
                                     uri=True, timeout=0.1)
        def database_signature(inquiry, original_id, supplement_id):
            """Bounded target facts; unrelated ledger writes do not invalidate them."""
            queries = (
                ("SELECT * FROM workflow_items WHERE inquiry_id=?", (inquiry,)),
                ("SELECT * FROM workflow_v12_inquiry_state WHERE inquiry_id=?", (inquiry,)),
                ("SELECT * FROM workflow_v12_purchase_state WHERE inquiry_id=?", (inquiry,)),
                ("SELECT * FROM workflow_v12_notification_commands WHERE command_id IN (?,?) ORDER BY command_id", (original_id, supplement_id)),
                ("SELECT * FROM workflow_v12_notification_recipients WHERE command_id IN (?,?) ORDER BY command_id,recipient_id LIMIT 65", (original_id, supplement_id)),
                ("SELECT * FROM workflow_mail_research WHERE task_id=?", (original_id,)),
                ("SELECT * FROM workflow_v12_events WHERE inquiry_id=? AND event_type='NOTIFICATION_DELIVERY_SUCCEEDED' ORDER BY event_id LIMIT 257", (inquiry,)),
            )
            result = []
            for index, (sql, args) in enumerate(queries):
                rows = connection.execute(sql, args).fetchall()
                if len(rows) > (64 if index == 4 else 256):
                    raise ValueError("SUPPLEMENT_EVIDENCE_TOO_LARGE")
                result.append(tuple(tuple(row) for row in rows))
            exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflow_v13_purchase_follow_up_episodes'").fetchone()
            episodes = connection.execute(
                "SELECT * FROM workflow_v13_purchase_follow_up_episodes WHERE inquiry_id=? ORDER BY rowid LIMIT 257", (inquiry,)).fetchall() if exists else None
            if episodes is not None and len(episodes) > 256:
                raise ValueError("SUPPLEMENT_EPISODES_TOO_LARGE")
            result.append(None if episodes is None else tuple(tuple(row) for row in episodes))
            return tuple(result)

        def projection_token(source):
            if not projection._revision_lock.acquire(blocking=False):
                raise ValueError("SUPPLEMENT_SOURCE_BUSY")
            try:
                return projection._sheet_revisions.get(source, 0), projection.rows.get(source), projection.guardable.get(source, False) and projection._observation_sequence.get(source) not in projection._updating.get(source, ())
            finally:
                projection._revision_lock.release()

        def brief_token(spreadsheet):
            if brief is None:
                return (0, None)
            peek = getattr(getattr(brief, "service", None), "peek_brief_token", None)
            if not callable(peek):
                raise ValueError("SUPPLEMENT_BRIEF_UNAVAILABLE")  # noqa: TRY004 - unavailable proof is a value failure
            return peek(spreadsheet)

        def same_brief(first, second):
            return first[0] == second[0] and first[1] is second[1]

        try:
            from src.workflow.automatic_admission import SHANGHAI
            projection, brief = self._source_projection, self._mail_brief
            initial_day = at.astimezone(SHANGHAI).date() if at is not None else None
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1048576)
            connection.execute("PRAGMA query_only=ON")
            deadline = monotonic()+0.1
            connection.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
            original_id = json.loads(command.review or "{}").get("business_supplement", {}).get("original", command.command_id)
            version = connection.execute("PRAGMA data_version").fetchone()[0]
            database_value = database_signature(command.inquiry_id, original_id, command.command_id)
            if connection.execute("PRAGMA data_version").fetchone()[0] != version or monotonic() >= deadline:
                raise ValueError("SUPPLEMENT_LEDGER_CHANGED")
            item = self._store.get_by_inquiry_id(command.inquiry_id, timeout=0.1, deadline=monotonic()+0.1)
            source = item.record_identity.worksheet
            revision, entry, guardable = projection_token(source)  # Entry holds immutable copied rows.
            if entry is None or not guardable:
                raise ValueError("SUPPLEMENT_SOURCE_UNCONFIRMED")
            brief_value = brief_token(source.spreadsheet)
        except Exception:
            connection.close()
            raise

        class Guard:
            def __call__(self):
                try:
                    if (self_backend._closed or self_backend._owner_stop_requested
                            or self_backend._stop.is_set() or self_backend._mail_brief is not brief):
                        return False
                    deadline = monotonic()+0.1
                    connection.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
                    current_revision, current, current_guardable = projection_token(source)
                    current_version = connection.execute("PRAGMA data_version").fetchone()[0]
                    database_valid = True
                    if current_version != version:
                        database_valid = (database_signature(command.inquiry_id, original_id, command.command_id) == database_value
                                          and connection.execute("PRAGMA data_version").fetchone()[0] == current_version)
                    valid = (current_revision == revision and current is entry and current_guardable
                             and same_brief(brief_token(source.spreadsheet), brief_value)
                             and database_valid and monotonic() < deadline)
                    if not (valid and self_backend._mail_brief is brief
                            and same_brief(brief_token(source.spreadsheet), brief_value)
                            and not self_backend._closed and not self_backend._owner_stop_requested
                            and not self_backend._stop.is_set() and monotonic() < deadline
                            and (initial_day is None or clock is not None and clock().astimezone(SHANGHAI).date() == initial_day)):
                        return False
                    last_revision, last_entry, last_guardable = projection_token(source)
                    return last_revision == revision and last_entry is entry and last_guardable
                except Exception:  # noqa: BLE001 - uncertain proof must defer the send
                    return False
            def close(self):
                connection.close()
        self_backend = self
        return Guard()

    def _prepare_business_mail(self, command, now):
        from .mail_research_composition import prepare_business_report
        return prepare_business_report(self, command, now)

    def _load_local_view(self):
        try:
            try:
                configured_excel = load_runtime_config(self.config_path).excel_output_path
                self._excel = (
                    configured_excel
                    if configured_excel.is_absolute()
                    else resolve_app_path(configured_excel, root=self.root)
                )
            except ResearchRuntimeConfigError as exc:
                log.debug("Research output path unavailable (%s)", type(exc).__name__)
            self._refresh_history(force=True)
            if self.production_path.is_file():
                try:
                    startup_cfg = json.loads(self.production_path.read_text(encoding="utf-8"))
                    path = resolve_app_path(Path(startup_cfg.get("sqlite_path", "runtime/production/workflow.sqlite3")), root=self.root)
                    self._startup_interruptions = read_startup_interruptions(path, intake_times=self._view_intake_times)
                    known = {o.inquiry_id for o in self._history}
                    self._history += tuple(Order(iid, model or "", brand, _integer(quantity, 0),
                        "待验证", None, None, OrderStatus.ERROR, (), "", "", None, None)
                        for iid, (_dto, model, brand, quantity) in self._startup_interruptions.items() if iid not in known)
                except (sqlite3.Error, ValueError):
                    self._state = RunState.MODULE_PAUSED
                    self._append_log("ERROR", "订单台账不可读，已停止共享业务；未恢复任何订单。")
            self._observation.enable(quotation=locals().get("startup_cfg", {}).get("v13_enabled") is True,
                                     tp=locals().get("startup_cfg", {}).get("tp_enabled") is True)
        except Exception:  # noqa: BLE001 - local display bootstrap, never raw data in diagnostics
            self._append_log("WARNING", "本地历史暂不可用，尚未执行业务操作。")
        finally:
            self._view_loading = False
            self._cache_workbench(force=True)

    def local_view_loading(self):
        return self._view_loading

    @staticmethod
    def _components():
        return ("Google Sheets", "Browser/CDP", "Credential", "Research")

    @property
    def run_id(self):
        with self._lock:
            return self._run_id

    @property
    def preview_mode(self) -> bool:
        """Read-only preview: render status, never start a process service."""
        return self._preview_mode

    @property
    def run_scope(self):
        return self._run_scope

    def scope_blockers(self) -> tuple[str, ...]:
        """Why Start would be refused right now (empty means allowed)."""
        if self._preview_mode:
            return ("PREVIEW_ONLY",)
        if not self._enforce_scope:
            return ()
        if self._run_scope is None:
            return ("SCOPE_MISSING",)
        return ()

    def _module_allowed(self, name: str) -> bool:
        """Scope narrowing for optional modules; never widens the config."""
        if not self._enforce_scope:
            return True
        scope = self._run_scope
        return scope is not None and scope.allows_module(name)

    def _run_notifications(self, now):
        """Single dispatch choke point: no SMTP outside the approved scope."""
        composition = self._v12_composition
        if composition is None:
            return 0
        if not self._module_allowed("notification") or not self._write_policy.allows("smtp"):
            return 0
        return composition.coordinator.run_notifications(now=now)

    def _attach_write_journal(self, db_path) -> None:
        """Load the durable write-intent ledger before any business work.

        A ledger that cannot be opened, created or read is a safety failure, not
        a warning: every external write is blocked for that reason until it is
        repaired. Nothing is cleared automatically.
        """
        try:
            if not Path(db_path).is_file():
                raise FileNotFoundError("workflow database is not initialised")
            journal = SqliteWriteIntentJournal(db_path)
            journal.migrate()
            pending = journal.open_documents()
        except Exception as exc:  # noqa: BLE001 - fail closed on any ledger failure
            self._write_policy.block_all_writes("WRITE_LEDGER_UNAVAILABLE")
            self._append_log("ERROR", "写入意图账本不可用，已禁止全部外部写入。")
            log.warning("write intent ledger unavailable; class=%s", type(exc).__name__)
            return
        self._page_admission.attach_write_journal(journal)
        if pending:
            self._append_log(
                "WARNING",
                f"存在 {len(pending)} 个未结算写入意图，相关文档的写入保持阻断。",
            )

    def effect_actions_blocked(self) -> bool:
        """RFQ-021 P0-C: the mail/login buttons must stay disabled here.

        Both drive Chrome, IMAP or order entry with no per-order filter, so a
        preview and any scoped run refuse them outright.
        """
        return self._preview_mode or self._enforce_scope

    def _external_action_allowed(self, target: str, label: str) -> bool:
        """RFQ-021 P0-C: operator actions are gated exactly like business writes."""
        if self._preview_mode:
            self._append_log("WARNING", f"安全预览模式不执行：{label}。")
            return False
        if not self._enforce_scope:
            return True
        if self._write_policy.allows(target):
            return True
        self._append_log("WARNING", f"当前受控范围不允许：{label}。")
        return False

    def may_start_process_services(self) -> bool:
        """RFQ-021 P0-B: IMAP/SMTP research starts only when explicitly allowed.

        ``start_process_services`` builds the mail-research service, which opens
        an IMAP session and can send mail. That is an independent external
        effect, so a preview never starts it and a scoped run starts it only
        when the scope names the notification module *and* the smtp target.
        """
        if self._preview_mode:
            return False
        if not self._enforce_scope:
            return True
        return self._module_allowed("notification") and self._write_policy.allows("smtp")

    def start(self):
        if self._preview_mode:
            self._append_log("WARNING", "安全预览模式不启动业务。")
            return False
        if self._enforce_scope and self._run_scope is None:
            self._append_log("ERROR", "未配置受控试运行范围，已拒绝启动业务。")
            return False
        if not self._mail_start_retry_lock.acquire(blocking=False):
            if monotonic() >= self._mail_start_busy_log_at:
                self._mail_start_busy_log_at = monotonic()+60
                self._append_log("WARNING", "独立服务正在初始化，业务启动暂时等待。")
            return False
        try:
            self._start_with_service_gate()
            return True
        finally:
            self._mail_start_retry_lock.release()

    def _start_with_service_gate(self):
        with self._lock:
            if (
                self._closed
                or self._closing_intent.is_set()
                or self._market_actors is not None
                or self._view_loading
                or self._state in (RunState.RUNNING, RunState.QUOTATION_RUNNING, RunState.STOPPING_AFTER_CYCLE)
                or (self._thread is not None and self._thread.is_alive())
                or (self._login_all_thread is not None and self._login_all_thread.is_alive())
            ):
                return
            from .operation_progress import OperationProgress
            self._operation_progress = OperationProgress()  # Old owner is confirmed drained by Start gates.
            self._runtime_stop_reason = None
            self._owner_stop_requested = False
            self._combined = None
            self._v13_ledger_ready = False
            self._v13_enabled = False
            self._v13_states.clear()
            self._v13_unbound.clear()
            self._idle_empty_polls = 0
            self._idle_login_since = utc_now()
            self._run_id = "run_" + str(uuid.uuid4())
            self._started = utc_now()
            self._stopped = None
            self._inquiries = []
            self._manual_request = None
            self._manual_busy = False
            self._manual_result = None
            self._poll_inquiries.clear()
            self._poll_quotation_completed.clear()
            self._dashboard_counts = None
            self._manual_inquiries.clear()
            self._results = ()
            self._last_poll = None
            self._next_poll_at = None
            self._site_outages.clear()
            self._site_manual_wait.clear()
            self._stop.clear()
            self._drain_due_on_stop.clear()
            self._research_ready = False
            self._poll_idle.set()
            self._login_alert_run_id = None
            self._state = RunState.RUNNING
            self._mail_initial_quiescence_lost = True
            self._thread = threading.Thread(
                target=self._run, name="production-launcher", daemon=False
            )
            self._thread.start()
            self._notify()

    def request_stop_after_cycle(self):
        with self._lock:
            if self._state in {RunState.RUNNING, RunState.QUOTATION_RUNNING}:
                self._state = RunState.STOPPING_AFTER_CYCLE
                self._owner_stop_requested = True
                self._next_poll_at = None
                with self._poll_gate:
                    self._drain_due_on_stop.set()
                    self._stop.set()
                    actors = self._market_actors
                    if actors is not None:
                        actors.request_stop()  # thread-safe atomic transport stop, no owner release here
                    self._manual_condition.notify_all()
                self._notify()

    def _immediate_stop_requested(self):
        return self._stop.is_set() and not self._drain_due_on_stop.is_set()

    def _run(self):
        try:
            cfg = json.loads(self.production_path.read_text(encoding="utf-8"))
            self._observation.enable(quotation=cfg.get("v13_enabled") is True,
                                     tp=cfg.get("tp_enabled") is True)
            if (
                not cfg.get("spreadsheet_id")
                or not cfg.get("worksheet_titles")
            ):
                raise ProductionConfigurationError(
                    "production.json requires spreadsheet_id and worksheet_titles"
                )
            rc = load_runtime_config(self.config_path)
            prepared = self._mail_research_prepared
            if prepared is not None and (cfg != prepared[0] or rc != prepared[1]):
                raise V12DatabaseError("workflow configuration changed; restart required")
            if not rc.excel_output_path.is_absolute():
                rc = replace(rc, excel_output_path=resolve_app_path(rc.excel_output_path, root=self.root))
            # Credential configuration can be checked before polling, while the
            # browser itself stays dormant until a due inquiry needs Research.
            # This keeps empty 15-minute Sheets polls from launching Chrome.
            credential_readiness = assess_readiness(
                rc.cdp.cdp_url,
                cdp_probe=lambda _url: True,
            )
            if credential_readiness.missing_site_ids:
                raise RuntimeError("Research credential readiness requires manual handling")
            web_service = build_google_web_service(
                rc.cdp.cdp_url, provider=lambda: self._google_playwright_provider(rc, cfg),
                on_read_success=lambda: self._site_recovered("Google Sheets"),
                read_guard=self._page_admission.require_open,
                stop_requested=self._immediate_stop_requested, page_admission=self._page_admission,
                on_transport_stalled=self._note_google_transport_stall)
            # A stalled Google page channel is repaired by re-attaching the CDP
            # client (never by killing Chrome), and only while this run owns it.
            self._web_attach_args = (rc, cfg)
            # ONE default-off switch. The CDP transport stays the fallback and keeps
            # owning the protected browser pages and the native 更新报价 button.
            sheet_service = self._sheet_service_for(cfg, web_service)
            reader = GoogleSheetsRowReader(sheet_service, retry_wait=self._stop.wait,
                                          on_observation=self._observe_source_rows,
                                          on_observation_start=self._source_projection.begin_update,
                                          on_live_observation=self._observe_catalog_rows)
            worksheets = tuple(
                WorksheetIdentity(cfg["spreadsheet_id"], title)
                for title in cfg["worksheet_titles"]
            )
            db = Path(cfg.get("sqlite_path", "runtime/production/workflow.sqlite3"))
            db = resolve_app_path(db, root=self.root)
            self._excel = (
                rc.excel_output_path
                if rc.excel_output_path.is_absolute()
                else resolve_app_path(rc.excel_output_path, root=self.root)
            )
            prepared = self._mail_research_prepared
            prepared_path = prepared[3].path if prepared is not None else None
            if ((self._mail_research_service is not None
                    and self._mail_research_service.store.path.resolve() != db.resolve())
                    or (prepared_path is not None and prepared_path.resolve() != db.resolve())):
                raise V12DatabaseError("workflow database configuration changed while process service is active")
            self._store = WorkflowStateStore(db)
            # The V1.2 release owns this startup boundary before any worker is
            # started.  The existing migration makes a verified timestamped
            # backup and only adds V1.2 schema; a clean V1.1 database therefore
            # never requires hand preparation.
            if self._mail_research_service is None and prepared is None:
                migrate_v12(db, db.parent / "backups", quiesce=lambda: nullcontext())
            # Otherwise process startup already completed this quiesced migration.
            # Do not repeat a quiescence assertion while independent SMTP runs.
            self._v12_store = V12Store(db)
            # RFQ-021: the durable write ledger is attached only after the V1.2
            # migration has created/validated this database. Creating the table
            # earlier would produce an empty file that the V1.1 baseline check
            # would (correctly) reject as a schema mismatch.
            self._attach_write_journal(db)
            follow_up_store = None
            if cfg.get("v13_enabled") is True or (
                    getattr(sys, "frozen", False) and Path(sys.executable).stem == "INSO_V1.3"):
                follow_up_store = V13PurchaseFollowUpStore(db)
                follow_up_store.migrate()
            status_writer = None
            write_service = sheet_service

            self._manual_reader = reader
            from src.sheets.tp_brief import BriefReader
            admission_brief = BriefReader(sheet_service, retry_wait=self._stop.wait)
            self._mail_brief = admission_brief

            def get_write_service():
                return write_service

            def get_status_writer():
                nonlocal status_writer
                if status_writer is None:
                    status_writer = GoogleSheetsPurchaseStatusWriter(
                        get_write_service()
                    )
                return status_writer

            self._purchase_completion = PurchaseCompletionActions(
                workflow_store=self._store, v12_store=self._v12_store,
                reader=reader, writer_factory=get_status_writer, follow_up_store=follow_up_store,
                mail_evidence=self._fault_evidence,
                # RFQ-021-R3 P0-A: background status reconciliation is an
                # automatic Google write; it must never touch an order that is
                # outside the approved scope.
                inquiry_ids=self._inquiry_scope,
                automatic_admission=lambda iid, at: getattr(self, "_owner_single_order", None) == iid
                    or self._current_mail_source(iid, at, module="inquiry") is not None,
            )
            # RFQ-003: historical unfinished rows are quarantined below before
            # workers start. Never release an old claim for automatic replay.
            research = build_research_service(
                rc,
                inso_operation_access=self._inso_operation_access,
                playwright_provider=self._research_playwright_provider,
                page_admission=self._page_admission,
                source_observer=self._observe_source_failure,
                inso_query=lambda iid, operation: self._run_inso_query(iid, operation, lambda: self._ensure_research_ready(rc, cfg)),
                source_query=lambda iid, site, operation: self._run_source_query(iid, site, operation,
                    lambda: self._open_research_session(rc, cfg)),
            )

            def prepare_research() -> None:
                self._ensure_research_ready(rc, cfg)

            research_observer = _Observer(
                research,
                self._seen,
                self._manual_review,
                prepare=prepare_research,
            )
            if self._v12_adapters is None:
                self._v12_adapters = V12ProductionAdapters.with_qq_smtp(
                    duplicate_checker=_PreparedDuplicateChecker(
                        InsoDuplicateHistoryChecker(
                            InsoDuplicateHistoryReader(
                                list_url="https://yingsuo.alperp.cn",
                                operation_access=self._inso_operation_access,
                                procurement_history=True,
                            )
                        ),
                        prepare_research,
                        begin_inquiry=self._begin_duplicate_check,
                        reset=self._close_inso_order_tab,
                        wait=self._stop.wait,
                        on_success=self._inquiry_query_recovered,
                    ),
                    research_facts=ResearchExcelFactsProvider(ResearchExcelOutput(self._excel)),
                    purchase_writer=_LivePurchaseDraftWriter(
                        self._inso_operation_access,
                        session_guard_factory=self._inso_purchase_session_guard,
                        entry_guard_factory=lambda: self._inso_purchase_session_guard(fresh=True),
                        login_problem=self._manual_review,
                        store=self._v12_store,
                        observe=self._observe_stage,
                        write_policy=self._write_policy,
                    ),
                    smtp_config=QQSMTPConfig(sender_address="1069599116@qq.com"),
                    recipients=(
                        NotificationRecipient("owner", "linan229@qq.com"),
                        NotificationRecipient("ops", "shawn@inso-hk.com"),
                    ),
                    save_reconciler=PlaywrightReadOnlySaveReconciler(
                        operation_access=self._inso_operation_access,
                        target_for_inquiry=lambda inquiry_id: self._save_target(inquiry_id),
                    ),
                )
            class AutomaticBrandUpdater:
                def update_brand(self, identity, brand):
                    from src.sheets.google_writer import GoogleSheetsBrandWriter
                    from src.workflow import SheetsSafeBrandUpdater

                    SheetsSafeBrandUpdater(
                        reader, GoogleSheetsBrandWriter(get_write_service()),
                        verify_readback=True,
                    ).update_brand(identity, brand)

            if self._v12_adapters is not None:
                self._v12_composition = compose_v12_production(
                    workflow_store=self._store,
                    v12_store=self._v12_store,
                    research=research_observer,
                    adapters=self._v12_adapters,
                    stop_requested=self._immediate_stop_requested,
                    on_result=self._complete_inquiry,
                    inquiry_ids=self._inquiry_scope,
                    row_wait=self._wait_between_rows,
                    brand_updater=AutomaticBrandUpdater(),
                    brief_snapshot=lambda ws: self._inquiry_brief_snapshot(admission_brief, ws),
                    clock=utc_now, notification_review=self._review_current_mail,
                    notification_prepare=self._prepare_business_mail,
                    notification_guard=self._supplement_delivery_guard,
                )
                self._v12_composition.coordinator.initialize_run_state(now=utc_now())
            else:
                if cfg.get("v12_release_required") is True:
                    raise V12DatabaseError("V1.2 production adapters are required")
                log.warning("V1.2 composition unavailable: production adapters are missing")
            # The V1.2 coordinator owns both polling and the synchronous
            # V1.1 Research worker it deliberately reuses.  Do not also start
            # the legacy worker loop: that would make the production path race
            # and could process an item without V1.2 duplicate/routing state.
            runtime = WorkflowRuntime(
                WorkflowPoller(self._store, reader),
                WorkflowWorker(self._store, research_observer, brand_updater=None),
                worksheets,
            )
            self._v13_enabled = (
                cfg.get("v13_enabled") is True
                or (getattr(sys, "frozen", False) and Path(sys.executable).stem == "INSO_V1.3")
            ) and self._module_allowed("quotation")
            self._observation.enable(quotation=self._v13_enabled, tp=cfg.get("tp_enabled") is True)
            if self._v13_enabled:
                holds = V13HoldStore(db)
                holds.migrate()
                self._v13_ledger_ready = True
                price_store = ProcurementPriceStore(db)
                price_store.migrate()
                location = quotation_location(cfg)  # Missing/unknown config stops before business.

                quotation_fx = EcbDailyUsdRmbProvider()

                def build_quotation(worksheet, *, source_store=None, source_reader=None, hold_store=None):
                    self._observe_stage("quotation", "检查采购报价与跟进", site="INSO")
                    active_reader = source_reader or reader
                    active_store = source_store or self._store
                    active_holds = hold_store or holds
                    from src.sheets.tp_brief import BriefReader
                    cached_brief = BriefReader(sheet_service)
                    cycle = V13QuotationCycle(reader=active_reader, store=active_store,
                        operations=self._v13_operations(rc, cfg), clock=utc_now,
                        wait=(self._closed_retry_wait if self._continuation_pump is not None else self._stop.wait),
                        stop_requested=self._stop.is_set, fx_provider=quotation_fx,
                        on_fx_success=lambda: self._site_recovered("汇率网站"),
                        on_query_success=lambda: self._site_recovered("INSO"),
                        automatic_refresh=source_store is None,
                        brief_snapshot=lambda ws: cached_brief.cached_lines(ws.spreadsheet))
                    def updater():
                        handle = self._v13_browser(rc, cfg)
                        try:
                            service = get_write_service()
                        except Exception:  # noqa: BLE001 - shared cached Sheets authorization boundary
                            raise V12Fault(FaultScope.GLOBAL_STOP,"SHEETS_AUTH_UNAVAILABLE") from None
                        return build_v13_quotation_updater(
                            service=service, source_reader=active_reader,
                            store=active_store, browser_handle=handle, location=location,
                            price_store=price_store, currency_rate=cycle.currency_rate,
                            persist_uncertain=lambda result: active_holds.hold(
                                replace(result, quotation=None), result.record_identity),
                            notify_refresh_uncertain=lambda result, old, new: self._notify_quotation(
                                result, *active_holds.hold(replace(result, quotation=None), result.record_identity), at=utc_now()),
                            wait=self._stop.wait, stop_requested=self._immediate_stop_requested,
                            notify_model_difference=lambda result, model: self._notify_model_difference(
                                result, model, at=utc_now()))
                    integrated = V13IntegratedCycle(reader=active_reader, store=active_store,
                        holds=active_holds, cycle=cycle, updater_factory=updater,
                        follow_up=PurchaseFollowUp(reader=active_reader, workflow_store=active_store,
                            v12_store=self._v12_store, clock=utc_now, episodes=follow_up_store,
                            brief_snapshot=lambda ws: admission_brief.cached_lines(ws.spreadsheet)).run,
                        notify=lambda result,key,episode: self._notify_quotation(
                            result,key,episode,at=utc_now()), observe=self._observe_quotation,
                        notify_intervention=self._notify_quote_intervention,
                        stop_requested=self._stop.is_set)
                    return integrated
                self._quotation_factory = build_quotation
                def run_quotation(worksheet, *, source_store=None, source_reader=None, hold_store=None):
                    integrated = build_quotation(worksheet, source_store=source_store,
                        source_reader=source_reader, hold_store=hold_store)
                    for recovery in range(4):
                        try:
                            if (self._market_actor_factory is None and self._module_execute is not None
                                    and self._module_contexts[-1:] == ["quotation"]):
                                return integrated.run(worksheet,
                                    after_closed_candidate=self._yield_quotation_to_tp)
                            return integrated.run(worksheet)
                        except V12Fault as exc:
                            if exc.reason != "CDP_SESSION_UNAVAILABLE" or recovery == 3:
                                raise
                            handle = self._browser_handle
                            if handle is not None:
                                handle.disconnect()
                            self._browser_handle = None
                            self._v13_browser(rc,cfg)
                self._manual_quote = (run_quotation, holds)
                self._combined = CombinedCycle(self._v12_composition.coordinator,
                    run_quotation, on_pause=self._pause_v12,
                    stop_requested=self._stop.is_set)
            self._manual_write_service = get_write_service
            # Page lifetime/ownership always belongs to the CDP transport,
            # even when reads and writes use the API transport.
            self._manual_page_service = web_service
            self._tp = None
            if cfg.get("tp_enabled") is True and self._module_allowed("tp"):
                from .tp_composition import build_tp_cycle
                def prepare_tp(key):
                    self._begin_inso_inquiry(key)
                    prepare_research()
                self._tp = build_tp_cycle(path=db, web=sheet_service, reader=reader,
                    research=research, outbox=self._v12_store,
                    worker=self._v12_composition.notification_worker, now=utc_now(),
                    prepare=prepare_tp, stop_requested=self._stop.is_set,
                    retry_wait=self._stop.wait, report_observer=self._remember_detailed_report)
            self._refresh_history(force=True)
            self._set_health(("正常", "待命", "正常", "正常"), "正常")

            independent = cfg.get("v16_enabled", getattr(sys, "frozen", False)
                and Path(sys.executable).stem in {"INSO_V1.6", "INSO_V1.7"}) is True
            if independent:
                configured = cfg.get("module_intervals_seconds", {})
                if not isinstance(configured, dict) or set(configured) - {"inquiry", "quotation", "tp"}:
                    raise ProductionConfigurationError("INVALID_MODULE_INTERVALS")
                periods = {"inquiry": configured.get("inquiry", 900)}
                if self._v13_enabled:
                    periods["quotation"] = configured.get("quotation", 900)
                if self._tp is not None:
                    periods["tp"] = configured.get("tp", 900)
                runtime.configure_modules(periods)
                self._module_runtime = runtime
                self._module_failures.clear()
                self._v12_composition.notification_worker.defer_delivery()

            poll_drained = threading.Event()

            def poll_loop():
                try:
                    if independent:
                        self._run_independent_poll(runtime, cfg, rc, web_service,
                                                   reader, worksheets, follow_up_store)
                        return
                    while True:
                        # This thread starts the Playwright client (the V1.2
                        # duplicate check prepares the session first), so it also
                        # has to stop clients parked by the worker thread's idle
                        # release. Stopping them anywhere else raises
                        # greenlet.error and orphans the driver process.
                        BrowserHandle.drain_deferred_stops()
                        with self._poll_gate:
                            if self._stop.is_set():
                                return
                            self._poll_idle.clear()
                            self._next_poll_at = None
                        try:
                            with web_service.poll_scope(), quotation_operation_scope(), reader.discovery_scope():
                                self._last_poll = utc_now()
                                self._cycle_id = "cycle_" + uuid.uuid4().hex
                                self._observation.begin_cycle()
                                self._notify()
                                self._begin_poll_projection()
                                self._check_site_recovery(rc, cfg)
                                self._refresh_dashboard_counts(reader, worksheets,
                                    episodes=follow_up_store, now=self._last_poll)
                                if self._combined is not None:
                                    self._combined.run(reader, worksheets, now=self._last_poll)
                                else:
                                    self._v12_composition.coordinator.begin_poll_cycle()
                                    from src.workflow.v13_integration import (
                                        poll_inquiry_worksheets,
                                    )
                                    poll_inquiry_worksheets(self._v12_composition.coordinator, reader, worksheets,
                                        now=self._last_poll, stop_requested=self._immediate_stop_requested)
                                if self._immediate_stop_requested():
                                    return
                                self._idle_login_tick(now=utc_now())
                                if self._immediate_stop_requested():
                                    return
                                self._purchase_completion.retry_saved_statuses(at=utc_now())
                                self._run_notifications(utc_now())
                                browser_state = "已连接" if self._research_ready else "待命"
                                if not self._site_outages:
                                    self._set_health(("正常", browser_state, "正常", "正常"), "正常")
                            if self._tp is not None and not self._stop.is_set():
                                self._observe_stage("tp", "读取目标价并核验订单")
                                # Previous scope releases its three source/input slots.
                                # TP reads own operation pages on THIS same poll thread.
                                self._tp.run(cfg["spreadsheet_id"], now=utc_now())
                                if self._tp.issues:
                                    self._append_log("WARNING", f"TP 有 {len(self._tp.issues)} 条来源或价格待核对，未自动处理。")
                            # Finish execution observation; the actual wait entry
                            # publishes its own read-only plan after cleanup.
                            self._observation.end_cycle(
                                stopped=self._stop.is_set())
                            self._cache_workbench(force=True)
                            self._notify()
                        except (sqlite3.Error, V12DatabaseError):
                            raise
                        except Exception as exc:
                            if not self._defer_website_poll(exc, runtime.poll_interval):
                                raise
                        finally:
                            original_failure = sys.exc_info()[1]
                            try:
                                self._close_inso_order_tab()
                            except Exception as cleanup:
                                log_step("inso-operation-cleanup", cause=cleanup)
                                if original_failure is None:
                                    failure = V12Fault(FaultScope.GLOBAL_STOP, "INSO_OPERATION_NOT_CLOSED")
                                    failure.__cause__ = cleanup
                                    if not self._defer_website_poll(failure, runtime.poll_interval):
                                        raise
                            finally:
                                self._poll_idle.set()
                        if self._wait_between_polls(runtime.poll_interval.total_seconds()):
                            return
                except V13Stopped:
                    pass
                except Exception as exc:  # noqa: BLE001 - fail closed at runtime boundary
                    self._runtime_error(exc)
                finally:
                    try:
                        self._retire_google_pages(web_service)
                    finally:
                        try:
                            if self._v13_enabled:
                                self._release_idle_browser(force=True)
                            BrowserHandle.drain_deferred_stops()
                        finally:
                            poll_drained.set()

            def worker_loop():
                try:
                    if independent and self._module_allowed("notification") and self._write_policy.allows("smtp"):
                        self._v12_composition.notification_worker.bind_delivery_thread()
                    while not self._stop.is_set():
                        try:
                            BrowserHandle.drain_deferred_stops()
                            self._refresh()
                            if self._v12_composition is not None:
                                self._run_notifications(utc_now())
                            self._release_idle_browser()
                        except Exception as exc:
                            if not self._defer_website_poll(exc, runtime.poll_interval):
                                raise
                        self._stop.wait(runtime.worker_idle_interval.total_seconds())
                except Exception as exc:  # noqa: BLE001 - local failure or proven prolonged outage
                    self._runtime_error(exc)
                finally:
                    # Stop can wake this worker before the poller records its
                    # safety incident. Keep the original SMTP owner for one
                    # final reviewed pass after that evidence is durable.
                    while not poll_drained.wait(1):
                        # The same SMTP owner can report an unreturned operation;
                        # this never pretends the browser owner has drained.
                        if self._runtime_stop_reason and self._v12_composition is not None:
                            try:
                                self._run_notifications(utc_now())
                            except Exception as error:  # noqa: BLE001 - original outbox owns retry/UNKNOWN
                                log.warning("Pending drain notification unavailable; class=%s", type(error).__name__)
                    try:
                        if self._runtime_stop_reason and self._v12_composition is not None:
                            self._run_notifications(utc_now())
                    except Exception as error:  # noqa: BLE001 - preserve original durable retry/UNKNOWN
                        log.warning("Final notification pass unavailable; class=%s", type(error).__name__)
                    finally:
                        BrowserHandle.drain_deferred_stops()

            poll_thread = threading.Thread(
                target=poll_loop, name="production-sheets-poller"
            )
            worker_thread = threading.Thread(
                target=worker_loop, name="production-research-worker"
            )
            poll_thread.start()
            worker_thread.start()
            while poll_thread.is_alive() or worker_thread.is_alive():
                self._refresh()
                poll_thread.join(timeout=0.1)
                worker_thread.join(timeout=0.1)
        except Exception as exc:  # noqa: BLE001 - fail closed at runtime boundary
            log.warning("Production runtime stopped (%s)", type(exc).__name__)
            self._append_log(
                "ERROR",
                f"需要人工处理：{type(exc).__name__}；请检查本地配置、授权、CDP 与人工验证状态",
            )
            self._runtime_error(exc)
        finally:
            self._refresh()
            if self._browser_handle is not None:
                self._research_cycle_drained = True
                self._release_idle_browser(force=True)
            with self._lock:
                if self._state not in {RunState.MANUAL_REVIEW, RunState.MODULE_PAUSED, RunState.GLOBAL_STOP}:
                    self._state = RunState.STOPPED
                self._stopped = utc_now()
                self._observation.end_cycle(stopped=True,
                    reason=None if self._state is RunState.STOPPED else "业务暂停，请核对异常与健康状态")
                self._cache_workbench(force=True)
                self._notify()

    def _page_service(self):
        """Pages always belong to the CDP transport, even with the API enabled."""
        service = self._manual_page_service
        if service is not None:
            return service
        return self._manual_write_service() if self._manual_write_service is not None else None

    def _sheet_service_for(self, cfg, web_service):
        """ONE default-off switch; the CDP transport stays the fallback."""
        section = cfg.get("google_api")
        if isinstance(section, dict) and section.get("enabled") is True:
            return self._google_api_service(cfg)
        return web_service

    def _google_api_service(self, cfg):
        """Build the one Service-Account transport the Owner may enable.

        The key file stays outside the repository and may be plain JSON or a
        DPAPI-protected copy of it. Failure to authorize is a configuration/
        credential condition, so it stops before any business runs, exactly like
        the existing cached write-service boundary.
        """
        section = cfg.get("google_api")
        path = section.get("service_account_file") if isinstance(section, dict) else None
        if not isinstance(path, str) or not path.strip():
            raise ProductionConfigurationError(
                "google_api.service_account_file is required when google_api.enabled is true"
            )
        resolved = Path(path)
        if not resolved.is_absolute():
            resolved = resolve_app_path(resolved, root=self.root)
        from src.sheets.google_api_service import build_service_account_sheets_service
        from src.sheets.google_oauth import (
            GoogleSheetsAuthorizationError,
            GoogleSheetsDependencyError,
        )
        try:
            return build_service_account_sheets_service(
                resolved, on_read_success=lambda: self._site_recovered("Google Sheets"),
                page_admission=getattr(self, "_page_admission", None),
                # The Owner browses Google through the system proxy; the API client
                # must follow the same route, or a readable sheet looks unreachable.
                proxy=section.get("proxy", "auto"))
        except (GoogleSheetsAuthorizationError, GoogleSheetsDependencyError) as exc:
            raise V12Fault(FaultScope.GLOBAL_STOP, "SHEETS_AUTH_UNAVAILABLE") from exc

    def _retire_google_pages(self, web_service):
        """Called on the original poller only after all module scopes unwind."""
        retire = getattr(web_service, "release_retained_pages", None)
        if not callable(retire):
            return  # Existing non-web transport ports have no retained pages.
        if (self._state in {RunState.MANUAL_REVIEW, RunState.MODULE_PAUSED, RunState.GLOBAL_STOP}
                or self._keepalive_protected_targets or self._site_manual_wait):
            return  # Human recovery surfaces must outlive this runtime.
        try:
            self._page_admission.require_open()
            handle = self._browser_handle
            if handle is not None and handle._owner_thread != threading.get_ident():
                raise V12Fault(FaultScope.GLOBAL_STOP, "GOOGLE_TAB_IDENTITY_UNCONFIRMED")
            if handle is not None and (handle.browser is None or not handle.browser.is_connected()):
                handle = None
            BrowserHandle.drain_deferred_stops()
            retire(browser_handle=handle)
        except Exception as exc:  # noqa: BLE001 - final uncertainty remains an original runtime safety fault
            log_step("google-final-page-retire", cause=exc)
            fault = exc if isinstance(exc, V12Fault) else V12Fault(
                FaultScope.GLOBAL_STOP, "GOOGLE_OPERATION_NOT_CLOSED")
            self._runtime_error(fault)

    def _publish_module_plans(self):
        runtime = self._module_runtime
        if runtime is None:
            return
        for key, (due, running, paused) in runtime.module_plans().items():
            if not running:
                self._observation.module_plan(key,
                    None if paused else utc_now() + timedelta(seconds=max(0, due-monotonic())),
                    paused=paused, reason=self._module_failures.get(key, (0, None))[1])

    def _run_independent_poll(self, runtime, cfg, rc, web, reader, worksheets, episodes):
        """One browser actor, independent deadlines; existing mail worker overlaps."""
        if self._market_actor_factory is not None:
            from .business_continuations import run_business_continuations
            return run_business_continuations(self, runtime, cfg, rc, web, reader, worksheets, episodes)
        def execute(module):
            self._last_poll = utc_now()
            self._cycle_id = "cycle_" + uuid.uuid4().hex
            self._log_module_cycle(module, "begin", 0)
            self._observation.begin_module(module)
            self._publish_module_plans()
            self._notify()
            with web.poll_scope(), quotation_operation_scope(), reader.discovery_scope():
                self._check_site_recovery(rc, cfg)
                if module == "inquiry":
                    self._begin_poll_projection()
                    if self._combined is not None:
                        self._combined.run_inquiry(reader, worksheets, now=utc_now())
                    else:
                        self._v12_composition.coordinator.begin_poll_cycle()
                        from src.workflow.v13_integration import poll_inquiry_worksheets
                        poll_inquiry_worksheets(self._v12_composition.coordinator, reader, worksheets,
                            now=utc_now(), stop_requested=self._immediate_stop_requested)
                    if not self._immediate_stop_requested():
                        self._purchase_completion.retry_saved_statuses(at=utc_now())
                        self._idle_login_tick(now=utc_now())
                elif module == "quotation":
                    self._combined.run_quotation(reader, worksheets)
                else:
                    self._observe_stage("tp", "读取目标价并核验订单")
                    self._tp.run(cfg["spreadsheet_id"], now=utc_now())
                    if self._tp.issues:
                        self._append_log("WARNING", f"TP 有 {len(self._tp.issues)} 条待核对，其他任务继续。")
                if module in {"inquiry", "quotation"} and not self._stop.is_set():
                    self._refresh_dashboard_counts(reader, worksheets, episodes=episodes, now=utc_now())
        self._module_execute = execute
        try:
            while not self._stop.is_set():
                BrowserHandle.drain_deferred_stops()
                module = runtime.claim_due_module()
                if module is None:
                    self._publish_module_plans()
                    if self._wait_between_polls(runtime.module_delay()):
                        break
                    continue
                with self._poll_gate:
                    if self._stop.is_set():
                        runtime.complete_module(module)
                        break
                    self._poll_idle.clear()
                    self._next_poll_at = None
                try:
                    self._run_independent_job(module)
                finally:
                    self._poll_idle.set()
        finally:
            self._module_execute = None
            self._module_runtime = None

    def _yield_quotation_to_tp(self, _result):
        """Lend only a confirmed closed scheduled quotation boundary; never preempt."""
        runtime = self._module_runtime
        if (runtime is None or self._market_actor_factory is not None
                or self._module_execute is None or self._manual_write_service is None
                or self._module_contexts[-1:] != ["quotation"]
                or self._state not in {RunState.RUNNING, RunState.QUOTATION_RUNNING}
                or self._stop.is_set() or self._module_pause_requested is not None
                or self._manual_busy or self._manual_request is not None or self._poll_idle.is_set()
                or self._inso_session is not None or self._active_inso_inquiry is not None
                or self._keepalive_protected_targets or self._site_manual_wait):
            return
        plan = runtime.module_plans().get("tp")
        if plan is None or plan[1] or plan[2] or plan[0] > monotonic():
            return
        self._page_admission.require_open()
        # Module release never releases a source lease. Conservatively decline
        # lending while ANY existing source transaction/request remains active.
        counts = runtime.order_resource_counts()
        if counts['active'] or counts['waiting']:
            return
        # One quote cycle spans multiple worksheets. A later clean worksheet
        # cannot erase an earlier durable uncertain-effect barrier.
        if self._manual_quote is None or any(row[3] in {
                'QUOTE_INPUT_WRITE_FAILED', 'QUOTE_INPUT_READBACK_MISMATCH',
                'UPDATE_RESULT_UNCONFIRMED', 'SOURCE_STATUS_NOT_UPDATED',
        } for row in self._manual_quote[1].active()):
            return
        page_service = self._page_service()
        if page_service is None or not settle_quotation_operations() or not page_service.operations_idle():
            return
        self._page_admission.require_open()
        if self._stop.is_set() or self._module_pause_requested is not None:
            return
        prior = self._observation.modules['quotation']
        self._observation.wait('quotation', '报价已安全收口，执行到期TP')
        runtime.yield_module_resource('quotation')
        try:
            # A completed quote may lend the Owner, not its live Google Page
            # wrappers. TP/session recovery can replace the shared CDP client.
            with self._page_service().suspend_idle_poll():
                with self._poll_gate:
                    module = (None if self._stop.is_set() else
                              runtime.claim_due_module(exclude=('quotation', 'inquiry')))
                if module is not None:
                    if self._stop.is_set():
                        runtime.complete_module(module)
                    else:
                        self._run_independent_job(module)
                self._page_admission.require_open()
        except V13Stopped:
            if not self._stop.is_set():
                runtime.abort_module_resource()
            raise
        except BaseException:
            # Escaping shared/unknown faults cannot resurrect outer ownership.
            runtime.abort_module_resource()
            self._state = RunState.GLOBAL_STOP
            self._stop.set()
            raise
        finally:
            if not runtime.module_resource_failed:
                runtime.resume_module_resource('quotation')
                if self._manual_reader is not None:
                    self._manual_reader.clear_discovery_snapshot()
                self._observation.stage('quotation', prior.stage, site=prior.site,
                                        order_ref=prior.order_ref)

    @foreground_resources
    def _run_independent_job(self, module, *, started=None):
        # Sync browser ownership is fixed to this thread. Only closed-row waits
        # nest here; business/session state must not be snapshotted or rolled back.
        nested = bool(self._module_contexts)
        parent = (self._cycle_id, self._last_poll, self._research_acquire_failure,
                  self._module_pause_requested)
        self._module_contexts.append(module)
        self._research_acquire_failure = None  # New execution never inherits another job's failure.
        try:
            from src.core import observe_browser_calls
            with self._operation_progress.scope(module) as native_progress, observe_browser_calls(native_progress), self._observation.module_scope(module):
                if started is None:
                    self._run_independent_job_scoped(module)
                else:
                    self._run_independent_job_scoped(module, started=started)
        finally:
            self._module_contexts.pop()
            self._module_pause_requested = parent[3]
            if nested:
                self._cycle_id, self._last_poll, self._research_acquire_failure = parent[:3]

    def _run_independent_job_scoped(self, module, *, started=None):
        runtime = self._module_runtime
        retry, paused, reason = None, False, None
        started = monotonic() if started is None else started
        outcome = "failed"
        try:
            self._module_pause_requested = None
            self._page_admission.require_open()
            try:
                self._module_execute(module)
            finally:
                self._page_admission.require_open()
            if self._module_pause_requested is not None:
                raise self._module_pause_requested
            self._module_failures.pop(module, None)
            outcome = "stopped" if self._stop.is_set() else "completed"
            if outcome == "completed":
                # A module that ran end-to-end is the only proof that its sites
                # recovered: an old red banner must not outlive the evidence.
                self._resolve_faults_after_success(module)
        except V13Stopped:
            outcome = "stopped"
            raise
        except (sqlite3.Error, V12DatabaseError):
            raise
        except Exception as exc:
            from src.workflow.v13_integration import is_isolated_source_read_error
            recoverable_inso = isinstance(exc, V12Fault) and exc.reason == "INSO_QUERY_RETRIES_EXHAUSTED"
            recoverable_read = recoverable_inso or is_isolated_source_read_error(exc) or isinstance(exc, GoogleReadTargetUnavailable)
            transient_session = _is_transient_inso_session_failure(exc)
            cause, seen = exc, set()
            while cause is not None and id(cause) not in seen:
                if isinstance(cause, V12Fault) and not recoverable_inso and not is_isolated_source_read_error(exc):
                    recoverable_read = False  # Shared classifier rejects auth/write/ownership faults.
                seen.add(id(cause))
                if isinstance(cause, (PageTargetCleanupError, OrderResourceOwnershipError)):
                    runtime.abort_module_resource()
                    self._state = RunState.GLOBAL_STOP
                    self._stop.set()
                    raise
                if ((isinstance(cause, (sqlite3.Error, V12DatabaseError, ProductionConfigurationError))
                        or (isinstance(cause, SecurityViolation) and not transient_session))
                        or getattr(cause, "reason", "") in {"MODULE_RESOURCE_OWNERSHIP_LOST",
                            "NOTIFICATION_WORKER_OWNERSHIP_LOST", "INSO_OPERATION_NOT_CLOSED",
                            "GOOGLE_OPERATION_NOT_CLOSED", "WORKFLOW_LEDGER_UNAVAILABLE",
                            "CDP_PAGE_CLEANUP_UNCONFIRMED", "CDP_PAGE_CREATION_UNCONFIRMED",
                            "CDP_PAGE_OWNERSHIP_UNCONFIRMED"}):
                    raise
                cause = cause.__cause__ or cause.__context__
            site = _website_failure(exc)
            if site is not None:
                outcome = "deferred"
                count = self._module_failures.get(module, (0, None))[0] + 1
                retry = min(900 * 2**min(count-1, 4), 10800)
                reason = f"等待{site}恢复"
                since = self._site_outages.get(site, monotonic())
                if site in {"Google Sheets", "INSO"} and recoverable_read:
                    if site == "Google Sheets":
                        reason = "表格读取未完成，等待下一轮重试"
                    # Keep the configured module cadence, bounded read attempts,
                    # and other modules alive even after hours of read failures.
                    # No permanent pause or source-wide outage claim is proved.
                    retry = None
                    self._defer_website_poll(
                        exc, runtime.poll_interval, notify=False, recoverable_read=True,
                        inquiry_query_exhausted=recoverable_inso and module == "inquiry",
                    )
                elif site != "Browser/CDP" and monotonic()-since >= 10800:
                    paused, retry, reason = True, None, f"{site}连续三小时未恢复，请人工处理"
                elif not self._defer_website_poll(exc, timedelta(seconds=retry)):
                    raise
                self._module_failures[module] = (count, reason)
            elif isinstance(exc, V12Fault) and exc.scope is FaultScope.V12_PAUSE:
                outcome = "paused"
                paused, reason = True, "模块安全暂停，请查看异常"
                self._module_failures[module] = (1, reason)
                self._append_log("ERROR", f"{module}已暂停，其他安全模块继续。")
            else:
                raise  # unknown/shared integrity or ownership fault is never swallowed
        finally:
            try:
                self._close_inso_order_tab()
            except PageTargetCleanupError:
                runtime.abort_module_resource()
                raise
            except Exception as cleanup:
                runtime.abort_module_resource()
                raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_OPERATION_NOT_CLOSED") from cleanup
            finally:
                if not runtime.module_resource_failed:
                    if module == "quotation" and outcome == "completed" and self._v12_store is not None:
                        self._v12_store.resolve_incidents("business_runtime", at=utc_now())
                    runtime.complete_module(module, retry_after=retry, pause=paused)
                else:
                    paused, reason = True, "共享资源状态未确认，已停止共享业务"
                    outcome = "failed"
                self._observation.module_plan(module, None if paused else
                    utc_now()+timedelta(seconds=max(0, runtime.module_plans()[module][0]-monotonic())),
                    paused=paused, reason=reason)
                self._observation.finish_module(module)
                self._log_module_cycle(module, outcome, max(0, monotonic()-started))
                self._publish_module_plans()
                self._cache_workbench(force=True)
                self._notify()

    def _log_module_cycle(self, module, phase, seconds):
        runtime = self._module_runtime
        plan = runtime.module_plans()[module]
        delay = None if plan[2] else max(0, plan[0]-monotonic())
        log.info("module cycle", extra={"cycle_id": self._cycle_id,
            "scheduled_module": module, "cycle_phase": phase,
            "cycle_elapsed": seconds, "cycle_due_in": delay})

    def _pause_v12(self, fault):
        if self._module_runtime is not None:
            if self._module_pause_requested is None:
                self._module_pause_requested = fault
            return  # independent loop classifies and isolates this exact module
        self._observation.pause("inquiry", "采购暂停；报价跟进沿用原有独立策略")
        if _website_failure(fault) is not None and not self._defer_website_poll(
                fault, timedelta(minutes=15), notify=False):
            self._runtime_error(fault)
            return
        with self._lock:
            self._state = RunState.QUOTATION_RUNNING
        inquiry = self._active_inso_inquiry or (self._inquiries[-1] if self._inquiries else None)
        if inquiry is not None:
            if inquiry not in self._manual_inquiries:
                self._record_fault_alert(inquiry,"FAULT",fault.reason)
        else:
            self._notify_runtime_fault(self._run_id or "run",fault.reason,at=utc_now())
        self._append_log("WARNING", "采购模块暂停，报价模块继续；请检查采购网站或订单。")
        self._notify()

    @foreground_resources
    def _v13_browser(self, rc, cfg):
        self._page_admission.require_open()
        for attempt in range(4):
            handle = self._browser_handle
            if handle is not None and handle.browser is not None and handle.browser.is_connected():
                bind_page_admission(handle.browser, self._page_admission)
                self._site_recovered("Browser/CDP")
                return handle
            try:
                if handle is not None:
                    handle.disconnect()
                self._browser_handle = self._browser_acquirer(rc.cdp.cdp_url,self.root,cfg,
                    probe=self.cdp_probe or probe_loopback_endpoint)
                if self._browser_handle.browser.is_connected():
                    bind_page_admission(self._browser_handle.browser, self._page_admission)
                    self._site_recovered("Browser/CDP")
                    return self._browser_handle
            except PageTargetCleanupError:
                raise
            except Exception:  # noqa: BLE001 - only shared CDP acquisition
                log.warning("V1.3 shared CDP recovery attempt failed")
        raise V12Fault(FaultScope.GLOBAL_STOP,"CDP_RECONNECT_EXHAUSTED")

    def _v13_operations(self, rc, cfg):
        backend = self
        class SharedOperations:
            current = None
            def open(self, inquiry_id):
                backend._seen(inquiry_id)
                backend._active_inso_inquiry = inquiry_id
                handle = backend._v13_browser(rc,cfg)
                try:
                    login = CoreLoginBridge().login(INSO_SITE_ID)
                except Exception:  # noqa: BLE001 - only the shared login bridge
                    login = None
                if login is None:
                    raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_QUOTATION_CREDENTIAL_UNAVAILABLE")
                self.current = quotation_operations(browser_handle=handle,login=login)
                return self.current.open(inquiry_id)
            def preserve(self):
                if self.current:
                    self.current.preserve()
            def reset(self):
                if self.current:
                    self.current.reset()
                    self.current = None
                backend._active_inso_inquiry = None
            def close(self):
                if self.current:
                    self.current.close()
                    self.current = None
                backend._active_inso_inquiry = None
        return SharedOperations()

    def _observe_quotation(self, result, key):
        self._invalidate_order_view(key)
        if result.row_error_reason is not None and result.row_error_reason.value == "UPDATE_RESULT_UNCONFIRMED":
            self._quotation_unknown_ids = self._quotation_unknown_ids | {result.inquiry_id or key}
        dto = quotation_gui(result,key)
        with self._lock:
            inquiry = result.inquiry_id or key
            self._poll_inquiries.add(inquiry)
            if result.outcome.value in {"NO_RECENT_QUOTE", "ROW_FAILED", "UPDATED_INSERTED", "UPDATED_ALREADY_EXISTS", "BASELINE_RECORDED", "PRICE_UNCHANGED", "QUOTE_AGE_EXPIRED", "QUOTE_AGE_UNVERIFIED"}:
                self._poll_quotation_completed.add(inquiry)
        if dto is not None:
            with self._lock:
                self._v13_states[key] = dto
                if result.inquiry_id is None:
                    self._v13_unbound[key] = Order(key,result.queried_mpn or "",None,0,
                        "",None,None,OrderStatus.ERROR,remark=dto.waiting_label,run_id=self._run_id or "",
                        source_sheet=result.source_worksheet.worksheet if result.source_worksheet else None,
                        source_row=result.source_row_position, module_id="quotation")
            if result.inquiry_id:
                self._seen(result.inquiry_id)
        log.warning("combined cycle result",extra={"cycle_id":getattr(self,"_cycle_id",None),
            "business_module":"V1.3","inquiry_id":result.inquiry_id,"stage":"quotation",
            "reason":result.row_error_reason.value if result.row_error_reason else result.outcome.value})
        if result.row_error_reason is not None and result.row_error_reason.value == "SOURCE_STATUS_NOT_UPDATED":
            self._append_log("WARNING", "报价脚本已成功，30秒内表格状态未更新；请查看订单详情，原保护继续保留。")
        self._refresh()
        self._notify()

    def _manual_idle(self):
        return (self._state in {RunState.RUNNING, RunState.QUOTATION_RUNNING}
            and self._next_poll_at is not None and self._next_poll_at > utc_now()
            and self._poll_idle.is_set() and not self._stop.is_set()
            and not self._manual_busy and self._manual_request is None)

    def _order_in_scope(self, inquiry_id) -> bool:
        """RFQ-021-R4: the single definition of "this run may touch this order".

        An unscoped run keeps its historical behaviour. A scoped run must be
        positive about the order: no scope object means no order is in scope.
        """
        if not getattr(self, "_enforce_scope", False):
            return True
        scope = getattr(self, "_run_scope", None)
        return scope is not None and inquiry_id in scope.inquiry_ids

    def _action_in_scope(self, action) -> bool:
        """RFQ-021-R3 P0-C: audit a manual action against modules and targets.

        A scoped run has no per-order filter for quotation/TP, so those actions
        are refused by module; a purchase needs the INSO write target.
        """
        if not self._enforce_scope:
            return True
        module = _ACTION_MODULE.get(action)
        if module is not None and not self._module_allowed(module):
            return False
        for target in _ACTION_WRITES.get(action, ()):
            if not self._write_policy.allows(target):
                return False
        return True

    def can_order_action(self, inquiry_id, action):
        with self._lock:
            # RFQ-021 P0-C: a preview must not expose an action that would drive
            # Chrome, mail or an external write; a scoped run only exposes the
            # orders it named.
            if self._preview_mode:
                return False
            if not self._order_in_scope(inquiry_id):
                return False
            if not self._action_in_scope(action):
                return False
            if not self._manual_idle() or self._store is None or self._manual_reader is None:
                return False
            try:
                if action == "tp":
                    return self._tp is not None and self._tp.store.manual_allowed(self._tp_key(inquiry_id))
                self._store.get_by_inquiry_id(inquiry_id)
                if action == "purchase":
                    return (self._state is RunState.RUNNING and self._v12_store is not None
                        and self._v12_store.manual_purchase_retry_allowed(inquiry_id))
                if action == "quotation" and self._manual_quote is not None:
                    try:
                        ManualRetryHolds(self._manual_quote[1], inquiry_id, self._store.get_by_inquiry_id(inquiry_id).record_identity)
                    except ValueError:
                        return False
                    return True
                if action == "resync":
                    # Owner action: re-read the row the human is pointing at and make
                    # the ledger agree with it. Requires a live source read, so the
                    # execution path owns the real checks.
                    return True
                return action == "edit"
            except (KeyError, sqlite3.Error, V12DatabaseError):
                return False

    def order_action_hint(self, inquiry_id, action):
        # Display only: no business lock, SQL, or cached authorization. The
        # canonical request/execute path always checks durable permissions.
        if getattr(self, "_preview_mode", False):
            return False
        if not self._order_in_scope(inquiry_id):
            return False
        # RFQ-021-R4: the hint must agree with the execution guard, or the button
        # advertises an action the backend will refuse. The guard stays canonical;
        # this only stops promising what it will not allow.
        if not self._action_in_scope(action):
            return False
        if not self._manual_idle() or self._store is None or self._manual_reader is None:
            return False
        order = next((o for o in self._view_snapshot.orders if o.inquiry_id == inquiry_id), None)
        if order is None:
            return False
        if action == "tp":
            key = order.inquiry_id if order.module_id == "tp" else order.tp_task_id
            target = next((o for o in self._view_snapshot.orders
                           if o.inquiry_id == key and o.module_id == "tp"), None)
            return (self._tp is not None and target is not None
                and target.business_status in {"MAIL_QUEUED", "FAILED"}
                and target.delivery_status in {None, "SENT", "PERMANENT_FAILURE"})
        if order.module_id == "tp":
            return False
        if action == "purchase":
            cached = self._view_state_cache.get(inquiry_id)
            dto = cached[1] if cached else None
            # A purchase exception is exactly what this one-order retry resolves:
            # a successfully restarted purchase clears the same ``ai-recognition``
            # scope. Blocking the hint on that very alert deadlocked the only
            # supported entry (live 2026-11-14: a CONTROL_NOT_FOUND exception left
            # 重跑采购流程 grey with no way to clear it). Authorisation is not
            # relaxed here -- it stays with can_order_action, which re-reads the
            # durable ledger and refuses every unknown/possibly-sent outcome.
            blocking = tuple(
                alert for alert in (dto.active_alerts if dto is not None else ())
                if alert.alert_type is not V12AlertCode.PURCHASE_EXCEPTION
            )
            return (self._state is RunState.RUNNING and self._v12_store is not None
                and dto is not None and not blocking
                and dto.business_label not in {
                    V12BusinessLabel.SUBMIT_UNCONFIRMED, V12BusinessLabel.INTERRUPTED_POSSIBLY_SENT,
                    V12BusinessLabel.STATUS_WRITE_PENDING, V12BusinessLabel.PURCHASE_SENT,
                    V12BusinessLabel.HUMAN_COMPLETED,
                }
                and order.delivery_status != "UNKNOWN")
        return (action == "edit" or action == "resync"
                or (action == "quotation" and self._manual_quote is not None))

    def request_order_action(self, inquiry_id, action, *, field=None, value=None):
        if self._preview_mode:
            return "安全预览模式不执行任何订单操作。"
        if not self._order_in_scope(inquiry_id):
            return "该订单不在本次受控试运行范围内。"
        if not self._action_in_scope(action):
            return "当前受控范围不允许该操作（模块或写入目标未授权）。"
        with self._manual_condition:
            if not self.can_order_action(inquiry_id, action):
                if action == "quotation" and self._manual_quote is not None:
                    # Reuse the canonical admission gate only to explain why the
                    # one-order retry is refused; nothing is executed here.
                    try:
                        ManualRetryHolds(
                            self._manual_quote[1], inquiry_id,
                            self._store.get_by_inquiry_id(inquiry_id).record_identity)
                    except ValueError as exc:
                        return str(exc)
                    except (KeyError, sqlite3.Error, V12DatabaseError):
                        pass
                return "仅能在倒计时期间操作可定位的订单；已发送或结果不明的采购不能重发。"
            try:
                if action == "edit":
                    value = editable_value(field, value)
            except ValueError as exc:
                return str(exc)
            self._manual_request = (uuid.uuid4().hex, inquiry_id, action, field, value)
            self._manual_result = None
            self._manual_condition.notify_all()
        self._notify()
        return None

    def get_manual_order_result(self):
        # Immutable reference published by the existing worker (Python 3.12).
        # GUI reads must not contend with the business lock held during SQL.
        return self._manual_result

    def _wait_between_polls(self, seconds):
        deadline = monotonic() + seconds
        self._publish_poll_wait(seconds, deadline=deadline)
        while not self._stop.is_set():
            # Give the shared browser back during idle time, on its owner thread.
            # A worker may queue teardown after this wait has already started.
            self._release_idle_browser()
            BrowserHandle.drain_deferred_stops()
            with self._manual_condition:
                if self._stop.is_set():
                    self._manual_request = None
                    self._next_poll_at = None
                    return True
                request, self._manual_request = self._manual_request, None
                if request is None:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        self._next_poll_at = None
                        return False
                    self._manual_condition.wait(min(remaining, 0.25))
                    continue
                self._manual_busy = True
                self._next_poll_at = None
                self._poll_idle.clear()
            self._notify()
            try:
                self._observe_stage("tp" if request[2] == "tp" else "quotation" if request[2] == "quotation" else "inquiry",
                                    "核验人工操作请求", order_ref=request[1])
                self._execute_order_action(request)
            finally:
                self._close_inso_order_tab()
                with self._lock:
                    self._manual_busy = False
                    self._poll_idle.set()
                self._observation.end_cycle(stopped=self._stop.is_set(), close_round=False)
                self._invalidate_order_view(request[1])
                self._cache_workbench(force=True)
                self._notify()
            deadline = monotonic() + seconds
            if self._module_runtime is not None:
                module = {"purchase": "inquiry", "quotation": "quotation", "tp": "tp"}.get(request[2], "inquiry")
                self._module_runtime.reset_module(module)
                self._publish_module_plans()
                deadline = monotonic() + self._module_runtime.module_delay()
            self._publish_poll_wait(seconds, close_round=False, deadline=deadline)
        with self._lock:
            self._next_poll_at = None
        return True

    def _publish_poll_wait(self, seconds, *, close_round=True, deadline=None):
        # One actual wait-entry/reset deadline for UI and manual permissions.
        # Called only after TP/owned-page cleanup; the original monotonic wait
        # and poll-idle/busy/durable authorization checks remain authoritative.
        deadline = monotonic() + seconds if deadline is None else deadline
        with self._lock:
            remaining = max(0, deadline - monotonic())
            self._next_poll_at = (utc_now() + timedelta(seconds=remaining)
                if self._state in {RunState.RUNNING, RunState.QUOTATION_RUNNING}
                and not self._stop.is_set() and remaining else None)
            planned = self._next_poll_at
        self._observation.end_cycle(planned,
            stopped=self._stop.is_set(), close_round=close_round,
            recovery_site=" / ".join(tuple(self._site_outages)) or None)
        if self._module_runtime is not None and not self._stop.is_set():
            self._publish_module_plans()
        # Publish only the changed time to the existing immutable view. Calling
        # _notify here would rescan durable state at every wait boundary.
        with self._snapshot_lock:
            self._view_snapshot = replace(self._view_snapshot,
                revision=self._view_snapshot.revision + 1,
                session=replace(self._view_snapshot.session, next_poll_at=planned))

    def _execute_order_action(self, request):
        previous = getattr(self, "_owner_single_order", None)
        self._owner_single_order = request[1]
        try:
            return self._execute_order_action_impl(request)
        finally:
            self._owner_single_order = previous

    @staticmethod
    def _resync_row_matches_article(identity, row, rows) -> bool:
        """The physical line is this order only when its article still matches.

        The explicit Owner action may correct quantity, importance, brand or complete
        the model text. The article text must remain non-empty and match the stored
        model (equal, or one completing the other), and the line must be the unique
        row for that model family. A wholly different part or a duplicate line still
        fails closed. Status is deliberately excluded: that is the field recovered.
        """

        from src.sheets.worksheet_schema import worksheet_schema

        schema = worksheet_schema(identity.worksheet.worksheet)
        stored_model = str(identity.identifying_snapshot.model or "").strip().casefold()

        def matches(candidate):
            live_model = str(candidate.cells.get(schema.model_column) or "").strip().casefold()
            if not stored_model or not live_model:
                return False
            if stored_model == live_model:
                return True
            if len(stored_model) < 4 or len(live_model) < 4:
                return False
            return stored_model in live_model or live_model in stored_model

        unique = [candidate for candidate in rows if matches(candidate)]
        return len(unique) == 1 and unique[0].row_position == row.row_position

    def _resync_effects_settled(self, inquiry_id, state, purchase) -> bool:
        """No unresolved purchase effect may be closed by a Sheet status edit.

        A saved purchase does not prove a pending Google status write or a
        possibly-sent Save was settled; those states stay blocked until their own
        receipts are reconciled. A pre-save projection with any dispatch receipt is
        also treated as unresolved because the projection and events disagree.
        """

        if state in {BusinessState.INTERRUPTED_POSSIBLY_SENT,
                     BusinessState.STATUS_WRITE_PENDING,
                     BusinessState.SUBMIT_UNCONFIRMED}:
            return False
        unresolved = {
            PurchaseOutcome.UNKNOWN_WRITE_OUTCOME,
            PurchaseOutcome.READ_ONLY_RECONCILIATION_REQUIRED,
            PurchaseOutcome.MANUAL_REVIEW,
            PurchaseOutcome.SUBMIT_UNCONFIRMED,
        }
        if purchase in unresolved:
            return False
        if purchase in {PurchaseOutcome.SAVED, PurchaseOutcome.CONFIRMED_NOT_SAVED}:
            return True
        dispatch_events = {
            EventType.SAVE_DISPATCH_ARMED,
            EventType.SAVE_CLICK_COMPLETED,
            EventType.SAVE_OUTCOME_UNKNOWN,
            EventType.PURCHASE_DATA_SAVED,
        }
        return not any(
            event.event_type in dispatch_events
            for event in self._v12_store.event_history(inquiry_id))

    def _recover_order_from_sheet(self, item, identity) -> str:
        """Owner action: make this order agree with the row it currently occupies.

        The human right-clicks the line they can see, so the physical row is the
        binding. The action stays fail-closed: a completed status is accepted only
        when the row still identifies the same article, the durable purchase is
        settled, and no quotation effect is held. It then re-points the ledger at
        the observed cells and closes only alerts that settled outcome answers; a
        possibly sent Save, failed mail or unknown quote stays visible and protected.
        """

        from src.sheets.pending import identify_worksheet_row
        from src.sheets.purchase_status import PURCHASE_COMPLETED_STATUSES
        from src.sheets.worksheet_schema import worksheet_schema

        schema = worksheet_schema(identity.worksheet.worksheet)
        rows = tuple(self._manual_reader.read_rows(identity.worksheet))
        anchors = [row for row in rows if row.row_position == identity.row_position]
        if len(anchors) != 1:
            raise ValueError("表格里找不到这一行（可能已删除），未做任何修改。")
        row = anchors[0]
        observed = row.cells.get(schema.status_column)
        status = observed.strip() if isinstance(observed, str) else ""
        if status not in PURCHASE_COMPLETED_STATUSES:
            raise ValueError(f"该行当前状态是「{status or '空'}」，不是已完成状态，未做任何修改。")
        if not self._resync_row_matches_article(identity, row, rows):
            raise ValueError("这一行已不是该订单（型号或数量不符，或存在重复行），未做任何修改。")

        try:
            state = self._v12_store.business_state(item.inquiry_id)
        except KeyError:
            state = None
        try:
            purchase = self._v12_store.purchase_state(item.inquiry_id)
        except KeyError:
            purchase = None
        if not self._resync_effects_settled(item.inquiry_id, state, purchase):
            raise ValueError(
                "该订单的采购结果未确认（可能已保存或仍待核实），不能按表格结案；"
                "原保护保留，请先在 INSO 核实。")
        if V13HoldStore(self._v12_store.database_path).blocks_inquiry_retry(
                item.inquiry_id, identity):
            raise ValueError(
                "该订单还有未结算的报价保护，不能按表格结案；"
                "请先核对原报价结果。")

        refreshed = identify_worksheet_row(identity.worksheet, row)
        if not self._store.rebind_identity(item.id, refreshed):
            raise ValueError("订单记录未能更新，未做任何修改。")
        now = utc_now()
        self._v12_store.set_business_state(
            item.inquiry_id, BusinessState.HUMAN_COMPLETED,
            WorkflowEvent(f"evt_{uuid.uuid4().hex}", item.inquiry_id,
                          EventType.HUMAN_RESOLUTION_RECORDED, now, "workflow"),
        )
        recoverable = {AlertType.DATA_QUALITY}
        if purchase in {PurchaseOutcome.SAVED, PurchaseOutcome.CONFIRMED_NOT_SAVED,
                        PurchaseOutcome.VALIDATION_FAILED,
                        PurchaseOutcome.PRE_SAVE_READY, PurchaseOutcome.AI_RECOGNIZED}:
            recoverable.add(AlertType.PURCHASE_EXCEPTION)
        self._v12_store.recover_stale_alerts(
            item.inquiry_id, at=now, alert_types=frozenset(recoverable))
        with self._lock:
            # The quotation observation for this order described the old state.
            self._v13_states.pop(item.inquiry_id, None)
            self._v13_unbound.pop(item.inquiry_id, None)
        return f"已按表格恢复：当前状态「{status}」，该订单已结案。"

    @foreground_resources
    def _execute_order_action_impl(self, request):
        request_id, inquiry, action, field, value = request
        success, message = False, "操作未执行。"
        # RFQ-021-R5: the request gate is not the only entrance -- tests, recovery
        # code and any future caller reach this executor directly. The final
        # function therefore repeats the same scope judgement before the first
        # effect, so no manual action can run outside an approved scope.
        if not self._order_in_scope(inquiry) or not self._action_in_scope(action):
            with self._lock:
                self._manual_result = ManualOrderResult(
                    request_id, inquiry, action, False,
                    "该操作不在本次受控试运行范围内，未执行。")
            self._notify()
            return
        try:
            if action == "tp":
                from src.sheets.tp_brief import TpLocalError
                from src.workflow.tp_research import load_order
                selected = None
                try:
                    key = self._tp_key(inquiry)
                    selected = self._tp.store.get(key)
                except KeyError as exc:
                    if exc.__cause__ is not None or exc.__context__ is not None:
                        raise
                if selected is None:
                    raise TpLocalError("TP_TASK_UNAVAILABLE")
                order = load_order(selected["order_json"])
                self._tp.run(order.spreadsheet, now=utc_now(), manual_key=key)
                with self._lock:
                    self._manual_result = ManualOrderResult(request_id, inquiry, action, True,
                        "TP 专项调研已完成并进入原有邮件队列。")
                self._notify()
                return
            item = self._store.get_by_inquiry_id(inquiry)
            identity = item.record_identity
            if action == "resync":
                message = self._recover_order_from_sheet(item, identity)
                self._refresh_history(force=True)
                with self._lock:
                    self._manual_result = ManualOrderResult(request_id, inquiry, action, True, message)
                self._notify()
                return
            record, status = current_record(self._manual_reader, identity.worksheet, identity.row_position)
            scoped_reader = SingleRowReader(self._manual_reader, identity.worksheet, identity.row_position)
            if action == "edit":
                from src.sheets.google_writer import GoogleSheetsBrandWriter
                writer = GoogleSheetsBrandWriter(self._manual_write_service())
                writer.write_order_field(identity.worksheet, identity.row_position, field, value)
                record, _ = current_record(self._manual_reader, identity.worksheet, identity.row_position)
                if getattr(record, "importance_raw" if field == "importance" else field) != value:
                    raise ValueError("写入结果未能确认，请重新读取表格；不会自动重复写入。")
                message = "单元格已同步并读回确认。"
            elif action == "purchase":
                if status != "未发":
                    raise ValueError("采购重跑要求当前Google状态为未发，未修改状态。")
                self._poll_quotation_completed.discard(inquiry)
                self._v13_states.pop(inquiry, None)
                self._v12_composition.coordinator.rerun_unsubmitted(inquiry, record, scoped_reader, now=utc_now())
                message = "采购流程本次处理结束，请查看订单状态。"
            else:
                if status not in {"发给采购", "采购已报价", "已报价给客户"}:
                    raise ValueError("报价重跑要求当前Google状态为发给采购、采购已报价或已报价给客户，未修改状态。")
                runner, holds = self._manual_quote
                manual_holds = ManualRetryHolds(holds, inquiry, identity)
                for key, _, observed, reason, _ in manual_holds.matched_old:
                    if reason == "SOURCE_STATUS_NOT_UPDATED" and status == "发给采购":
                        snapshot = json.loads(observed)["identifying_snapshot"]
                        if all(snapshot[name] == getattr(record, name) for name in ("model", "brand", "quantity")):
                            raise ValueError("此前报价脚本已成功，主表状态待核对；不会重复更新报价。")
                results = runner(identity.worksheet, source_reader=scoped_reader,
                    source_store=CurrentQuotationStore(item, record), hold_store=manual_holds)
                if not self._stop.is_set():
                    manual_holds.finalize(results)
                message = "报价流程本次处理结束，请查看订单状态。"
            if action != "edit":
                record, _ = current_record(self._manual_reader, identity.worksheet, identity.row_position)
            with self._lock:
                self._source_overrides[inquiry] = {"model": record.model, "brand": record.brand,
                    "quantity": _integer(record.quantity, 0), "importance": record.importance_raw}
            success = True
            self._refresh_history(force=True)
        except V12Fault as exc:
            if self._defer_website_poll(exc, timedelta(minutes=15)):
                message = "网站暂不可用，程序等待恢复；本次手动操作未确认，不会自动重做。"
            elif exc.scope is FaultScope.GLOBAL_STOP:
                raise
            else:
                if self._combined is not None:
                    self._combined.v12_paused = True
                self._pause_v12(exc)
                message = "采购流程需要人工处理，报价轮询保持原有独立策略。"
        except (KeyError, ValueError) as exc:
            if action == "tp":
                from src.workflow.tp_research import tp_local_failure_reason
                if not tp_local_failure_reason(exc):
                    raise  # Unknown shared validation/ownership faults keep old policy.
            message = ("TP 来源、目标价或邮件发送记录需核对，本次未重复发送。" if action == "tp" else
                       str(exc) if isinstance(exc, ValueError) else "找不到订单的源表定位，未执行操作。")
        except Exception:  # noqa: BLE001 - targeted edit/read failure is shown without raw provider text
            if action != "edit":
                raise V12Fault(FaultScope.GLOBAL_STOP, "V13_INTERNAL_FAILURE" if action == "quotation" else "V12_MANUAL_RETRY_FAILED") from None
            message = "单元格同步失败或结果未确认，请重新读取表格；不会自动重复写入。"
        with self._lock:
            self._manual_result = ManualOrderResult(request_id, inquiry, action, success, message)
        self._append_log("INFO" if success else "WARNING", message)
        self._refresh()

    def _refresh_dashboard_counts(self, reader, worksheets, *, episodes, now):
        live_before = getattr(reader, "live_read_revision", None)
        try:
            counts = read_dashboard_counts(reader, worksheets, store=self._store,
                                           episodes=episodes, now=now)
        except Exception as error:
            from src.workflow.v13_integration import is_isolated_source_read_error
            if not is_isolated_source_read_error(error):
                raise
            with self._lock:
                self._dashboard_counts = None  # Unknown counts never become false zeroes.
            self._notify()
            return
        if live_before is None or reader.live_read_revision != live_before:
            self._site_recovered("Google Sheets")
        with self._lock:
            self._dashboard_counts = counts
        self._notify()

    def _begin_poll_projection(self):
        with self._lock:
            self._poll_inquiries.clear()
            self._poll_quotation_completed.clear()
            self._next_poll_at = None
        self._notify()

    def _seen(self, inquiry):
        with self._lock:
            self._poll_inquiries.add(inquiry)
            if inquiry not in self._inquiries:
                self._inquiries.append(inquiry)

    def _observe_source_failure(self, inquiry_id, result):
        self._observation.finish_stage("tp" if inquiry_id.startswith("tp_") else "inquiry")
        self._observe_stage("tp" if inquiry_id.startswith("tp_") else "inquiry",
                            "处理已读来源结果", order_ref=inquiry_id)
        if result.outcome is not SourceOutcome.SOURCE_UNAVAILABLE:
            return
        code = next((str(f.value) for f in result.evidence.fields if f.key == "failure_code"), "SOURCE_UNAVAILABLE")
        inso_auth_stop = result.source is ResearchSource.INSO and code in _INSO_AUTH_STOP_CODES
        notified = self._v12_store is not None
        if notified:
            ordinary = not (isinstance(inquiry_id, str) and inquiry_id.startswith("tp_"))
            mpn = self._store.get_by_inquiry_id(inquiry_id).mpn if self._store is not None and ordinary else None
            notify_website_issue(self._v12_store, inquiry_id if ordinary else None, result.source,
                "AUTHENTICATION_REQUIRED" if inso_auth_stop else code, mpn=mpn, at=utc_now())
        login = (inso_auth_stop if result.source is ResearchSource.INSO else
                 any(token in code for token in ("LOGIN", "CREDENTIAL", "AUTHENTICATION", "VERIFICATION", "CHALLENGE", "SESSION_STALE")))
        if result.source is ResearchSource.IC_NET:
            if code in {"MANUAL_VERIFICATION_REQUIRED", "INTERACTIVE_CHALLENGE_REQUIRED", "CAPTCHA_REQUIRED",
                        "OTP_REQUIRED", "CREDENTIAL_REJECTED", "CREDENTIALS_UNAVAILABLE", "CREDENTIAL_NOT_CONFIGURED"}:
                self._site_manual_wait.add("IC.net")
                if self._v13_ledger_ready:
                    self._notify_runtime_fault(self._cycle_id or "manual-icnet", "IC_NET_VERIFICATION_REQUIRED", at=utc_now())
            self._manual_review(inquiry_id, "IC.net：需要人工验证" if login else "IC.net：查询不可用", notify=False)
            raise V12Fault(FaultScope.V12_PAUSE, "IC_NET_UNAVAILABLE")
        if result.source is ResearchSource.INSO and login:
            self._manual_review(inquiry_id, "INSO：" + code, notify=False)
            raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_AUTHENTICATION_REQUIRED")

    def _run_inso_query(self, inquiry_id, operation, prepare):
        first_attempt = True
        last_result = None

        def prepare_attempt():
            nonlocal first_attempt
            if first_attempt:
                first_attempt = False
                return
            self._begin_inso_inquiry(inquiry_id)
            prepare()

        def read_attempt():
            nonlocal last_result
            try:
                last_result = operation()
                return last_result
            except (sqlite3.Error, V12DatabaseError, V12Fault, InsoAuthenticationError):
                raise
            except Exception:  # noqa: BLE001 - failed reads never become empty history
                last_result = None
                return None

        def succeeded(result):
            if result is None:
                return False
            code = next((str(f.value) for f in result.evidence.fields if f.key == "failure_code"), "SOURCE_UNAVAILABLE")
            if result.outcome is not SourceOutcome.SOURCE_UNAVAILABLE or "FX" in code:
                self._site_recovered("INSO")
            if result.outcome is SourceOutcome.SOURCE_UNAVAILABLE and code in _INSO_AUTH_STOP_CODES:
                self._observe_source_failure(inquiry_id, result)
            return result.outcome is not SourceOutcome.SOURCE_UNAVAILABLE or "FX" in code

        try:
            return run_inso_query(
                read_attempt, prepare=prepare_attempt, succeeded=succeeded,
                reset=self._close_inso_order_tab,
                wait=self._closed_retry_wait if self._continuation_pump is not None else self._stop.wait,
            )
        except V12Fault as exc:
            if exc.reason == "INSO_QUERY_RETRIES_EXHAUSTED" and last_result is not None:
                self._observe_source_failure(inquiry_id, last_result)
            raise

    @foreground_resources
    def _run_source_query(self, inquiry_id, site, operation, reconnect):
        self._observe_stage("tp" if inquiry_id.startswith("tp_") else "inquiry",
                            "六源价格查询", site=site.value, order_ref=inquiry_id)
        from src.core.site_retry import SITE_RETRY_DELAYS, retryable_site_failure

        for attempt in range(4):
            if self._stop.is_set():
                raise V12Fault(FaultScope.V12_PAUSE, "STOP_REQUESTED")
            module = "tp" if inquiry_id.startswith("tp_") else "inquiry"
            self._observe_stage(module, "六源价格查询" if not attempt else f"价格查询重试 {attempt}",
                                site=site.value, order_ref=inquiry_id)
            result = self._run_source_query_once(inquiry_id, site, operation, reconnect)
            source = result.source_result if site is ResearchSource.IC_NET else result
            if source.outcome is not SourceOutcome.SOURCE_UNAVAILABLE:
                self._site_recovered("INSO" if site is ResearchSource.INSO else
                                     "IC.net" if site is ResearchSource.IC_NET else site.value)
            code = next((str(f.value) for f in source.evidence.fields if f.key == "failure_code"), "")
            if (source.outcome is not SourceOutcome.SOURCE_UNAVAILABLE or site is ResearchSource.INSO
                    or not retryable_site_failure(code) or attempt == 3):
                return result
            self._observation.wait(module, "等待网站重试", site=site.value)
            if self._stop.wait(SITE_RETRY_DELAYS[attempt]):
                raise V12Fault(FaultScope.V12_PAUSE, "STOP_REQUESTED")
        raise AssertionError("bounded source loop exhausted")

    def _run_source_query_once(self, inquiry_id, site, operation, reconnect):
        """Three bounded shared-CDP recoveries, independent of per-query retry."""
        for attempt in range(4):
            admission = getattr(self, "_page_admission", None)
            if admission is not None:
                admission.require_open()
            try:
                result = operation()
            finally:
                # Adapters may translate the original browser exception into a
                # generic unavailable result. Never accept that after resource
                # uncertainty, reconnect, aggregate or prepare a notification.
                if admission is not None:
                    admission.require_open()
            source_result = result.source_result if site is ResearchSource.IC_NET else result
            code = next((str(f.value) for f in source_result.evidence.fields if f.key == "failure_code"), "")
            if not any(token in code for token in ("CDP", "PLAYWRIGHT", "CONTEXT")):
                return result
            if attempt == 3:
                raise V12Fault(FaultScope.GLOBAL_STOP, "CDP_RECONNECT_EXHAUSTED")
            self._release_idle_browser(force=True)
            try:
                self._begin_inso_inquiry(inquiry_id)
                reconnect()
            except BrowserBootstrapError as exc:
                if isinstance(exc.__cause__, InsoAuthenticationError):
                    raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_AUTHENTICATION_REQUIRED") from exc
                if attempt == 2:
                    raise V12Fault(FaultScope.GLOBAL_STOP, "CDP_RECONNECT_EXHAUSTED") from exc
        raise AssertionError("bounded CDP loop exhausted")

    def _begin_duplicate_check(self, inquiry_id):
        self._begin_inso_inquiry(inquiry_id)
        self._observe_stage("inquiry", "检查近七天重复采购记录", site="INSO", order_ref=inquiry_id)

    @foreground_resources
    def _begin_inso_inquiry(self, inquiry_id):
        self._observe_stage("tp" if inquiry_id.startswith("tp_") else "inquiry",
                            "准备订单调研会话", order_ref=inquiry_id)
        self._seen(inquiry_id)
        if self._active_inso_inquiry != inquiry_id:
            self._close_inso_order_tab()
            self._active_inso_inquiry = inquiry_id

    @staticmethod
    def _page_target_id(page):
        session = page.context.new_cdp_session(page)
        try:
            return session.send("Target.getTargetInfo")["targetInfo"]["targetId"]
        finally:
            session.detach()

    def _protect_keepalive_pages(self, pages):
        for page in pages:
            if not page.is_closed() and page.url != "about:blank":
                self._keepalive_protected_targets.add(self._page_target_id(page))

    def _live_keepalive_pages(self, browser):
        if not self._keepalive_protected_targets:
            return ()
        context, = browser.contexts
        live = {self._page_target_id(p): p for p in context.pages if not p.is_closed()}
        self._keepalive_protected_targets.intersection_update(live)
        return tuple(live[target] for target in self._keepalive_protected_targets)

    def _park_browser(self, browser):
        protected = self._live_keepalive_pages(browser)
        if protected or self._site_manual_wait:
            context, = browser.contexts
            if not any(not p.is_closed() and p.url == "about:blank" for p in context.pages):
                new_background_page(browser, context, timeout_ms=10000)
            return
        park_shared_cdp(browser)

    def _close_inso_order_tab(self, *, preserve=False):
        self._page_admission.require_open()
        session = self._inso_session
        if preserve and session is not None:
            try:
                try:
                    pages = (session.operation_access().operation_page().page,)
                except Exception:  # noqa: BLE001 - an expired lease must not discard any review page
                    pages = tuple(self._browser_handle.browser.contexts[0].pages)
                self._protect_keepalive_pages(pages)
            except Exception as exc:  # noqa: BLE001 - preserve every page if review identity cannot be pinned
                self._state = RunState.MODULE_PAUSED
                self._stop.set()
                self._set_health(("已暂停", "需要核对", "未核验", "已暂停"), "订单页面待核对")
                log_step("purchase-review-page-unconfirmed", cause=exc)
                self._append_log("ERROR", "待核对订单的页面保护尚未确认，业务已暂停；原浏览器及页面保留，禁止重发。")
        preserve |= "INSO" in self._site_manual_wait
        if not preserve and session is not None and self._state not in {RunState.MANUAL_REVIEW, RunState.MODULE_PAUSED, RunState.GLOBAL_STOP}:
            close = getattr(session, "close_owned_operation_tab", None)
            protected = False
            if self._keepalive_protected_targets:
                try:
                    page = session.operation_access().operation_page().page
                    protected = self._page_target_id(page) in self._keepalive_protected_targets
                except Exception:  # noqa: BLE001 - uncertain owned page must remain available to the Owner
                    protected = True
            if callable(close) and not protected:
                close()
        self._inso_session = None
        self._inso_guard = None
        self._research_ready = False
        self._active_inso_inquiry = None
        browser = getattr(self._browser_handle, "browser", None)
        if not preserve and browser is not None and self._state not in {RunState.MANUAL_REVIEW, RunState.MODULE_PAUSED, RunState.GLOBAL_STOP}:
            self._park_browser(browser)

    def _complete_inquiry(self, result):
        """Settle each row before starting the next; never defer to batch drain."""
        self._row_loan_ready = False
        preserve = True  # An exception before settlement must retain the surface.
        self._observe_stage("inquiry", "核验采购处理与邮件状态", order_ref=result.inquiry_id)
        try:
            log.warning("combined cycle result", extra={"cycle_id":getattr(self,"_cycle_id",None),
                "business_module":"V1.2","inquiry_id":result.inquiry_id,"stage":"purchase",
                "reason":getattr(getattr(result,"business_state",None),"value","UNKNOWN")})
            self._seen(result.inquiry_id)
            settled = self._purchase_completion.process(result, at=utc_now())
            preserve = settled is not True
            self._run_notifications(utc_now())
            self._invalidate_order_view(result.inquiry_id)
            if settled is False:
                preserve = True
                self._append_log("ERROR", "当前订单结果待核对，已保留页面并阻止该单重发；其他安全订单继续处理。")
            self._refresh()
            self._notify()
        finally:
            self._close_inso_order_tab(preserve=preserve)
        if not preserve:
            try:
                self._row_loan_ready = self._purchase_completion.row_loan_confirmed(result) is True
            except Exception as error:  # noqa: BLE001 - unavailable optional proof denies only the loan
                log_step("row-loan-unconfirmed", cause=error)

    def _ensure_research_ready(self, research_config, production_config) -> None:
        """Start or reuse CDP only for a due inquiry, then verify readiness."""

        with self._research_gate:
            if self._research_ready:
                return
            # The duplicate lookup and Research both prepare this one session,
            # so a poll may ask twice. Acquiring the browser is the expensive and
            # side-effecting step: remember a failure for the rest of the poll so
            # each poll attempts it exactly once, then recovers on the next poll.
            failure = self._research_acquire_failure
            if failure is not None and failure[0] == self._last_poll:
                raise failure[1]
            try:
                for attempt in range(3):
                    try:
                        self._open_research_session(research_config, production_config)
                        break
                    except BrowserBootstrapError as failure:
                        if isinstance(failure.__cause__, InsoAuthenticationError):
                            raise
                        if attempt == 2:
                            raise V12Fault(FaultScope.GLOBAL_STOP, "CDP_RECONNECT_EXHAUSTED") from failure
            except BrowserBootstrapError as exc:
                self._research_acquire_failure = (self._last_poll, exc)
                raise
        self._set_health(("正常", "已连接", "正常", "正常"), "正常")

    @foreground_resources
    def _open_research_session(self, research_config, production_config) -> None:
        """Acquire or reuse the approved CDP browser and verify the INSO shell."""

        self._page_admission.require_open()
        probe = self.cdp_probe or probe_loopback_endpoint
        try:
            self._browser_handle = self._browser_handle or self._browser_acquirer(
                research_config.cdp.cdp_url,
                self.root,
                production_config,
                probe=probe,
            )
        except BrowserBootstrapError:
            raise
        except Exception as exc:
            raise BrowserBootstrapError(
                "approved CDP browser could not be acquired"
            ) from exc
        if self._browser_handle.browser is not None:
            bind_page_admission(self._browser_handle.browser, self._page_admission)
        try:
            readiness = assess_readiness(
                research_config.cdp.cdp_url,
                cdp_probe=probe,
            )
        except Exception as exc:
            self._discard_unready_browser()
            raise BrowserBootstrapError("CDP research readiness failed") from exc
        if not readiness.ready:
            self._discard_unready_browser()
            raise BrowserBootstrapError("CDP research readiness failed")
        try:
            if self._browser_handle.browser is not None:
                self._park_browser(self._browser_handle.browser)
            self._research_cycle_drained = False
            self._inso_session = attach_inso_research_session(
                research_config.cdp.cdp_url,
                self._browser_handle,
                cycle_id=self._run_id or "research-cycle",
                cycle_is_drained=lambda _cycle: self._research_cycle_drained,
                login=CoreLoginBridge().login(INSO_SITE_ID),
                fresh_page=True,
            )
            self._inso_cdp_url = research_config.cdp.cdp_url
            self._inso_guard = None
        except Exception as exc:
            self._discard_unready_browser()
            raise BrowserBootstrapError(
                "INSO research session identity could not be verified"
            ) from exc
        self._research_ready = True

    def _discard_unready_browser(self) -> None:
        """Close a just-acquired owned browser when readiness cannot be proven."""

        handle = self._browser_handle
        session = self._inso_session
        self._browser_handle = None
        self._inso_session = None
        self._inso_guard = None
        self._research_ready = False
        if session is not None and not self._keepalive_protected_targets:
            try:
                self._research_cycle_drained = True
                session.close_after_drain()
            except Exception as exc:  # noqa: BLE001 - cleanup boundary
                log.warning("Unready INSO session shutdown failed (%s)", type(exc).__name__)
        if handle is not None and (session is None or self._keepalive_protected_targets):
            try:
                if self._keepalive_protected_targets:
                    handle.disconnect()
                else:
                    handle.close()
            except Exception as exc:  # noqa: BLE001 - cleanup boundary
                log.warning("Unready browser shutdown failed (%s)", type(exc).__name__)

    def _release_idle_browser(self, *, force: bool = False) -> None:
        """Release an app-owned browser after this due-work batch is drained."""

        if not force and not self._poll_idle.is_set():
            # A poll is mid-flow: the V1.2 handoff still owns the shared INSO
            # session for its duplicate lookup, Research and routing. The worker
            # tick runs every second, so releasing here tore the session out from
            # under that work and made every attempt fail.
            return
        with self._research_gate:
            if not self._research_ready and self._browser_handle is None:
                return
            self._research_cycle_drained = True
            handle = self._browser_handle
            session = self._inso_session
            self._browser_handle = None
            self._inso_session = None
            self._inso_guard = None
            self._research_ready = False
        try:
            self._page_admission.require_open()
        except PageTargetCleanupError:
            # No generic park/close sweep when a target's creation/ownership is
            # uncertain. Detach this client only; keep every browser page.
            if handle is not None:
                handle.disconnect()
            return
        if (self._keepalive_protected_targets or self._site_manual_wait) and handle is not None:
            handle.disconnect()  # Target IDs/human wait survive detach; never close protected pages.
            return
        if handle is not None and self._state in {
            RunState.MANUAL_REVIEW, RunState.MODULE_PAUSED, RunState.GLOBAL_STOP,
        }:
            # A human-needed page is not a drained order. Detach only the client;
            # never close its lease/tab, Chrome, context, profile or cookies.
            disconnect = getattr(handle, "disconnect", None)
            if callable(disconnect):
                try:
                    disconnect()
                except Exception as exc:  # noqa: BLE001 - preserve the human page even if detach fails
                    log.warning("Paused client detach failed (%s)", type(exc).__name__)
            return
        if session is not None:
            try:
                session.close_after_drain()
            except Exception as exc:  # noqa: BLE001 - cleanup boundary
                log.warning("INSO session shutdown failed (%s)", type(exc).__name__)
        if handle is not None and (session is None or self._keepalive_protected_targets):
            try:
                if self._keepalive_protected_targets:
                    handle.disconnect()
                else:
                    handle.close()
            except Exception as exc:  # noqa: BLE001 - cleanup boundary
                log.warning("Idle browser shutdown failed (%s)", type(exc).__name__)
        with self._lock:
            running = self._state is RunState.RUNNING and not self._site_outages
        if running:
            self._set_health(("正常", "待命", "正常", "正常"), "正常")

    def _inso_operation_access(self):
        session = self._inso_session
        if session is None:
            raise BrowserBootstrapError("verified INSO Research session is unavailable")
        return session.operation_access()

    def _inso_context(self):
        """Return the one live browsing context, or fail closed.

        The session probe and the re-login both act on it, so an ambiguous or
        missing context must stop recovery rather than be guessed at.
        """

        browser = getattr(self._browser_handle, "browser", None)
        if browser is None:
            session = self._inso_session
            browser = getattr(getattr(session, "lease", None), "browser", None)
            browser = getattr(browser, "browser", None)
        contexts = tuple(getattr(browser, "contexts", ())) if browser is not None else ()
        if len(contexts) != 1:
            raise InsoAuthenticationError("AUTHENTICATION_REQUIRED")
        return contexts[0]

    def _inso_purchase_session_guard(self, *, fresh=False):
        """Build the guard that owns in-run login recovery, once per session.

        Returns ``None`` when there is no session or no stored credential: the
        guard is an addition, so a launcher that cannot build one keeps the
        pre-existing fail-closed behaviour instead of inventing a new failure.
        """

        session = self._inso_session
        if session is None:
            if fresh:
                raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_PURCHASE_ENTRY_SESSION_MISSING")
            return None
        cached = self._inso_guard
        if not fresh and cached is not None and cached[0] is session:
            return cached[1]
        login = CoreLoginBridge().login(INSO_SITE_ID)
        if login is None:
            if fresh:
                raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_PURCHASE_ENTRY_CREDENTIAL_UNAVAILABLE")
            log.warning("no stored INSO credential: session recovery is unavailable")
            return None
        if fresh:
            self._return_purchase_read_page(session)
            return self._purchase_entry_on_fresh_page(login)
        guard = InsoSessionGuard(
            login=login,
            context=self._inso_context,
            page=lambda: session.operation_access().operation_page().page,
            reattach=lambda: self._reattach_inso_session(
                operation_page=guard.authenticated_page,
                owns_operation_page=session.owns_operation_page,
            ),
        )
        self._inso_guard = (session, guard)
        return guard

    def _return_purchase_read_page(self, session):
        """Return a completed read page before entering the purchase draft."""
        # Revoke the old slot before making any call that can leave its native
        # state uncertain. Module cleanup may still run after this exception.
        self._inso_session = self._inso_guard = None
        self._research_ready = False
        reason = "CDP_PAGE_OWNERSHIP_UNCONFIRMED"
        try:
            self._page_admission.require_open()
            page = session.operation_access().operation_page().page
            if not session.owns_operation_page:
                raise SecurityViolation("purchase read page is unowned")
            if ("INSO" in self._site_manual_wait
                    or (self._keepalive_protected_targets
                        and self._page_target_id(page) in self._keepalive_protected_targets)):
                reason = "CDP_PAGE_PROTECTED"
                raise SecurityViolation("INSO_PURCHASE_READ_PAGE_PROTECTED")
            reason = "CDP_PAGE_CLEANUP_UNCONFIRMED"
            # Navigating this used shell to login can show its native leave prompt.
            # The owned-tab close uses Chrome's normal close without beforeunload.
            context = self._inso_context()
            if not any(other is not page and not other.is_closed() for other in context.pages):
                park_shared_cdp(context.browser)
            session.close_owned_operation_tab()
            if not page.is_closed():
                raise SecurityViolation("INSO_OPERATION_NOT_CLOSED")
        except PageTargetCleanupError as fault:
            self._page_admission.invalidate(fault)
            raise V12Fault(FaultScope.GLOBAL_STOP, fault.reason) from fault
        except Exception as exc:  # noqa: BLE001 - an unproven page must survive all cleanup
            kind = PageTargetCleanupError if reason == "CDP_PAGE_CLEANUP_UNCONFIRMED" else PageTargetOwnershipError
            fault = kind((exc,))
            fault.reason = reason
            fault.__cause__ = exc
            self._page_admission.invalidate(fault)
            raise V12Fault(FaultScope.GLOBAL_STOP, reason) from fault

    def _purchase_entry_on_fresh_page(self, login):
        owner = "purchase-entry"
        page = None
        handle = self._browser_handle

        def open_page():
            nonlocal page
            try:
                context = self._inso_context()
                page = new_background_page(context.browser, context, timeout_ms=10000, owner=owner)
            except Exception as exc:
                fault = exc if isinstance(exc, PageTargetCleanupError) else PageTargetCreationUncertain((exc,))
                self._page_admission.invalidate(fault)
                if fault is exc:
                    raise
                raise fault from exc
            return page

        def bind_page():
            try:
                if native_page_owner(page) != owner or page_owner(page) not in (None, owner):
                    raise PageTargetOwnershipError((ValueError("PURCHASE_NEW_PAGE_OWNER_UNCONFIRMED"),))
            except Exception as exc:
                fault = exc if isinstance(exc, PageTargetCleanupError) else PageTargetOwnershipError((exc,))
                self._page_admission.invalidate(fault)
                if fault is exc:
                    raise
                raise fault from exc
            try:
                self._reattach_inso_session(
                    operation_page=page, owns_operation_page=True,
                    preserve_operation_page_on_failure=True,
                )
            except PageTargetCleanupError as fault:
                self._page_admission.invalidate(fault)
                raise
            except Exception as exc:
                fault = PageTargetOwnershipError((exc,))
                fault.reason = "CDP_PAGE_REATTACH_UNCONFIRMED"
                self._page_admission.invalidate(fault)
                raise fault from exc

        def failed(status):
            self._inso_session = self._inso_guard = None
            self._research_ready = False
            try:
                if page is not None and not page.is_closed():
                    if status.reason_code in {
                        "MANUAL_VERIFICATION_REQUIRED", "SESSION_IDENTITY_UNVERIFIED",
                        "AUTHENTICATED_SHELL_UNAVAILABLE",
                    }:
                        self._protect_keepalive_pages((page,))
                    else:
                        self._reclaim_failed_purchase_page(page, owner)
            except Exception as exc:
                fault = exc if isinstance(exc, PageTargetCleanupError) else PageTargetCleanupError((exc,))
                self._page_admission.invalidate(fault)
                raise V12Fault(FaultScope.GLOBAL_STOP, fault.reason) from exc
            finally:
                if handle is not None:
                    self._browser_handle = None
                    try:
                        handle.disconnect()
                    except Exception as exc:  # noqa: BLE001 - never close Chrome to compensate
                        log_step("purchase-entry-client-detach", cause=exc)

        return InsoSessionGuard(login=login, context=self._inso_context, page=open_page,
                               reattach=bind_page, on_failure=failed)

    def _reclaim_failed_purchase_page(self, page, owner):
        self._page_admission.require_open()
        if (native_page_owner(page) != owner or page_owner(page) not in (None, owner)
                or self._page_target_id(page) in self._keepalive_protected_targets
                or "INSO" in self._site_manual_wait):
            raise PageTargetOwnershipError((ValueError("PURCHASE_NEW_PAGE_OWNER_UNCONFIRMED"),))
        bounded_browser_call(page, "close")
        if not page.is_closed():
            raise PageTargetCleanupError(())

    def _reattach_inso_session(
        self, *, operation_page=None, owns_operation_page=False,
        preserve_operation_page_on_failure=False,
    ) -> None:
        """Re-lease the verified shell after an in-run re-login.

        A lease is pinned to one page identity, so a login invalidates it even
        though the session is healthy again. The old lease is dropped and never
        closed: the browser is shared, and closing it here would tear down the
        session this call has just restored.
        """

        with self._research_gate:
            handle = self._browser_handle
            cdp_url = self._inso_cdp_url
            if handle is None or not cdp_url:
                raise InsoAuthenticationError("AUTHENTICATION_REQUIRED")
            previous = self._inso_session
            self._inso_session = None
            self._inso_guard = None
            self._research_ready = False
            if previous is not None:
                invalidate = getattr(
                    getattr(previous, "lease", None), "invalidate", None
                )
                if callable(invalidate):
                    invalidate()
            self._research_cycle_drained = False
            self._inso_session = attach_inso_research_session(
                cdp_url,
                handle,
                cycle_id=self._run_id or "research-cycle",
                cycle_is_drained=lambda _cycle: self._research_cycle_drained,
                # The guard has just logged in and clicked the native menu.
                # Re-lease that verified page; a second login here navigates
                # away from it and races the lease we are trying to establish.
                operation_page=operation_page,
                owns_operation_page=owns_operation_page,
                preserve_operation_page_on_failure=preserve_operation_page_on_failure,
            )
            self._research_ready = True
        self._set_health(("正常", "已连接", "正常", "正常"), "正常")

    def _google_playwright_provider(self, rc, cfg):
        # Reuse canonical attach/resume when Sheets now needs Chrome before Research.
        handle = self._v13_browser(rc, cfg)
        if handle is None or handle._owner_thread != threading.get_ident():
            return None
        return self._research_playwright_provider()

    def _research_playwright_provider(self):
        """Return the launcher's live ``(playwright, browser)`` CDP attachment.

        Playwright's synchronous API can only be started once per thread, so the
        browser-backed Research sources must reuse this single protected session
        instead of opening their own. Returns ``None`` until the session is
        acquired (and after it is released), which lets each source fall back to
        its own connection rather than failing.
        """

        handle = self._browser_handle
        playwright = getattr(handle, "playwright", None)
        browser = getattr(handle, "browser", None)
        if playwright is None or browser is None:
            return None
        bind_page_admission(browser, self._page_admission)
        return playwright, browser

    def _save_target(self, inquiry_id):
        if self._store is None:
            return None
        if self._v12_store is not None and any(
            event.event_type is EventType.SAVE_DISPATCH_ARMED
            for event in self._v12_store.event_history(inquiry_id)
        ):
            # Restart cannot reconstruct the baseline. Never use the legacy
            # old-record lookup for a new Save-and-Send attempt.
            return None
        try:
            item = self._store.get_by_inquiry_id(inquiry_id)
        except KeyError:
            return None
        brand = item.resolved_brand or item.brand
        if not isinstance(brand, str):
            return None
        return SaveReconciliationTarget(item.mpn, brand, item.quantity)

    def _site_recovered(self, site):
        # RFQ-027: generic INSO recovery stays independent -- a successful
        # quotation/TP/Research read really does clear the generic INSO outage.
        # It must not, however, settle the pre-purchase query incident: that one
        # has its own evidence and its own 45-minute clock. Narrowing happens by
        # diagnostic identity so neither recovery can erase the other.
        if site == "INSO":
            self._hydrate_fault_diagnostics()
        blocked = site == "INSO" and self._inquiry_query_blocked_at is not None
        # RFQ-021-R5: an incident record can carry per-order evidence about any
        # order on that site. A scoped trial settles the program-level incidents
        # (and its own orders) but leaves an out-of-scope order's alert evidence
        # exactly as it was; an unscoped run keeps the historical behaviour.
        # A module-wide settle is skipped while the procurement query is still
        # blocked; the per-diagnostic path below then settles only the generic
        # ones and leaves that incident active.
        if (not blocked and self._v12_store is not None
                and callable(getattr(self._v12_store, "resolve_incidents", None))):
            if getattr(self, "_enforce_scope", False):
                scope = getattr(self, "_run_scope", None)
                self._v12_store.resolve_incidents(
                    site, at=utc_now(),
                    within=(scope.inquiry_ids if scope is not None else frozenset()))
            else:
                self._v12_store.resolve_incidents(site, at=utc_now())
        with self._lock:
            self._site_outages.pop(site, None)
            self._site_manual_wait.discard(site)
            self._site_fault_since.pop(site, None)
        self._resolve_faults(
            site=site,
            skip_codes=(_PROCUREMENT_QUERY_FAULT,) if blocked else ())

    def _inquiry_query_recovered(self):
        """Clear the pre-purchase query blockage after the query itself worked.

        Called only when an ERP procurement-history query returned a settled
        answer (duplicate or not). It is the single recovery basis for
        ``INSO_INQUIRY_QUERY_WAITING_RECOVERY``, and it settles only that
        diagnostic -- generic INSO faults keep their own evidence and their own
        recovery path.
        """

        self._hydrate_fault_diagnostics()
        with self._lock:
            blocked = self._inquiry_query_blocked_at
            self._inquiry_query_blocked_at = None
            others = tuple(
                item for item in self._faults
                if item.active and item.site == "INSO"
                and item.code != _PROCUREMENT_QUERY_FAULT)
            if not others and "INSO" not in self._site_manual_wait:
                # The outage entry existed only because this query failed.
                self._site_outages.pop("INSO", None)
                self._site_fault_since.pop("INSO", None)
        if blocked is not None:
            log.info("Pre-purchase ERP query recovered after %.0f s",
                     max(0.0, (utc_now() - blocked).total_seconds()))
        self._resolve_faults(reason=_PROCUREMENT_QUERY_FAULT)

    def _check_site_recovery(self, rc=None, cfg=None):
        with self._lock:
            waiting = set(self._site_outages)
            manual_inso = "INSO" in self._site_manual_wait
        if "Browser/CDP" in waiting and self._inso_session is not None:
            self._close_inso_order_tab()
        if manual_inso:
            from .inso_session import authenticated_inso_shell_available
            if self._browser_handle is None and rc is not None:
                self._v13_browser(rc, cfg)
            browser = getattr(self._browser_handle, "browser", None)
            if not authenticated_inso_shell_available(browser):
                raise InsoAuthenticationError("MANUAL_VERIFICATION_REQUIRED")
            with self._lock:
                self._site_manual_wait.discard("INSO")
        if self._combined is not None and waiting & {"INSO", "IC.net"}:
            self._combined.v12_paused = False
            if self._state is RunState.QUOTATION_RUNNING:
                self._state = RunState.RUNNING

    def _note_google_transport_stall(self):
        """Remember that a page-level command went unanswered in this poll."""

        self._google_stall_at = utc_now()

    def _recover_google_transport(self):
        """Drop and rebuild our own CDP client after a stalled page channel.

        Chrome is never killed, replaced or repointed: the standing rule is one
        browser, one profile, one port. Only the program's own attachment is
        rebuilt, which is exactly what a manual restart used to do by hand.
        """

        if self._google_stall_at is None or self._web_attach_args is None:
            return False
        if self._inso_session is not None or self._active_inso_inquiry is not None:
            return False  # An INSO order surface may be mid-write; keep its client.
        if (self._google_reattached_at is not None
                and monotonic() - self._google_reattached_at < 120):
            return False  # Bounded: one re-attach per two minutes, never a loop.
        rc, cfg = self._web_attach_args
        self._google_stall_at = None
        self._google_reattached_at = monotonic()
        handle = self._browser_handle
        log.warning("Google page channel stalled; re-attaching the CDP client")
        try:
            if handle is not None:
                handle.disconnect()
            self._browser_handle = None
            self._v13_browser(rc, cfg)
        except Exception as exc:  # noqa: BLE001 - the deferral below still holds
            log.warning("CDP re-attach after a stalled read failed (%s)",
                        type(exc).__name__)
            return False
        return True

    def _defer_website_poll(self, exc, interval, *, notify=True, recoverable_read=False,
                            inquiry_query_exhausted=False):
        site = _website_failure(exc)
        if site is None:
            return False
        if site == "Google Sheets" and not recoverable_read:
            # Reuse the canonical source-read classifier instead of adding one.
            # A bounded read attempt that is provably read-side only (owned page
            # loss, download/transport timeout) is not a Google-wide outage: it
            # keeps its normal cadence, never mails a technical fault and never
            # grows into a permanent pause.
            from src.workflow.v13_integration import is_isolated_source_read_error
            recoverable_read = (isinstance(exc, GoogleReadTargetUnavailable)
                                or is_isolated_source_read_error(exc))
        with self._lock:
            if self._stop.is_set():
                return True  # Explicit Owner stop always wins over automatic recovery.
            since = self._site_outages.setdefault(site, monotonic())
            self._site_fault_since.setdefault(site, utc_now())
            if inquiry_query_exhausted and self._inquiry_query_blocked_at is None:
                self._inquiry_query_blocked_at = utc_now()
            if not recoverable_read and site != "Browser/CDP" and monotonic() - since >= 3 * 60 * 60:
                return False
            cause, visited = exc, set()
            while cause is not None and id(cause) not in visited:
                visited.add(id(cause))
                if getattr(cause, "reason_code", "") in {
                    "MANUAL_VERIFICATION_REQUIRED", "CREDENTIAL_REJECTED", "AUTHENTICATION_REQUIRED",
                    "SESSION_IDENTITY_UNVERIFIED",
                } and site == "INSO":
                    self._site_manual_wait.add(site)
                cause = cause.__cause__ or cause.__context__
            if self._state is not RunState.STOPPING_AFTER_CYCLE:
                self._state = RunState.RUNNING
            self._next_poll_at = utc_now() + interval
            detail = ("等待人工完成登录或验证，程序会自动检查恢复；不会自动重复提交。"
                      if site in self._site_manual_wait else
                      "采购前 ERP 查询未成功，订单仍在采购队列；程序会自动重试，"
                      "查重未通过前不会提交采购。" if inquiry_query_exhausted else
                      "必要操作暂未成功，等待下一轮恢复；不会自动重复提交。")
            overall = ("表格读取未完成，等待下一轮重试"
                       if site == "Google Sheets" and recoverable_read else
                       "询价采购等待 ERP 查询恢复" if inquiry_query_exhausted else
                       f"等待{site}恢复")
            self._health = HealthReport(tuple(
                HealthItem(name, "等待恢复" if name == site or name == "Research" else "待命", detail)
                for name in self._components()), overall)
        # Keep the existing read-exhaustion message/dedup contract.
        if notify and not recoverable_read and site == "Google Sheets" and self._defer_google_read_poll(exc, interval):
            return True
        reason = {"INSO": "INSO_WAITING_RECOVERY", "Google Sheets": "GOOGLE_WAITING_RECOVERY",
                  "IC.net": "IC_NET_WAITING_RECOVERY", "Browser/CDP": "BROWSER_WAITING_RECOVERY",
                  "汇率网站": "FX_WAITING_RECOVERY", "Findchips": "FINDCHIPS_WAITING_RECOVERY",
                  "华强": "HQEW_WAITING_RECOVERY", "立创": "LCSC_WAITING_RECOVERY",
                  "正能量": "BOM_AI_WAITING_RECOVERY"}[site]
        stalled = site == "Google Sheets" and _page_channel_stalled(exc)
        reattached = self._recover_google_transport() if stalled else False
        if stalled:
            # The sheet is reachable; the program's own page channel is not. Say
            # so, instead of reporting a Google outage the Owner can disprove.
            reason = "GOOGLE_PAGE_UNRESPONSIVE"
        if inquiry_query_exhausted:
            reason = "INSO_INQUIRY_QUERY_WAITING_RECOVERY"
        log.warning("Website recovery deferred", extra={
            "runtime_reason": reason, "runtime_cause": type(exc).__name__,
            "runtime_trigger": exc.reason if isinstance(exc, V12Fault) else None,
            "runtime_stage": _failure_stage_label(exc) or "",
            "runtime_chain": _failure_chain(exc)})
        # A deferral that sends no mail and raises no alert is still a fault the
        # Owner must be able to read in the GUI. After the TLS fix this is the
        # most common fault path, so silence here would be a hole, not a feature:
        # record it locally, never mail it, never alert an order, keep the run.
        if inquiry_query_exhausted:
            diagnostic = self._record_fault_diagnostic(
                reason, site=site, stage="采购前 ERP 查询",
                cause_class=self._fault_cause_label(exc),
                escalation="本轮已推迟。持续 45 分钟仍未恢复时，按既有规则通知负责人。",
                external_effect="本次查询未完成，未新增外部写入意图",
                impact="受阻订单仍在采购队列；报价与 TP 保持各自调度。",
                next_retry_at=utc_now() + interval, deferred=True,
            )
            if self._v13_ledger_ready:
                self._notify_runtime_fault(
                    f"{self._run_id or 'run'}:{site}:{since}", reason,
                    at=utc_now(), diagnostic=diagnostic,
                )
        elif recoverable_read or not notify:
            self._record_fault_diagnostic(reason, site=site,
                stage=_failure_stage_label(exc),
                cause_class=self._fault_cause_label(exc),
                escalation=("已自动断开并重新连接程序自己的浏览器连接（Chrome 未被关闭），"
                            "下一轮继续读取；业务未停止，本次不发邮件提醒"
                            if reattached else
                            "已自动推迟到下一轮，业务未停止；本次不发邮件提醒"),
                external_effect="本次仅记录读取/连接重试，未新增外部写入意图",
                next_retry_at=utc_now() + interval, deferred=True)
        if notify and not recoverable_read and self._v13_ledger_ready:
            self._notify_runtime_fault( f"{self._run_id or 'run'}:{site}:{since}", reason,
                at=utc_now(), cause_class=self._fault_cause_label(exc))
        elif notify and not recoverable_read:
            self._alert_owner_of_login(stop_reason=f"{site}等待恢复；程序未停止")
        self._notify()
        return True

    def _defer_google_read_poll(self, exc, interval):
        from src.sheets.google_reader import GoogleSheetsReadUnavailable

        cause, visited = exc, set()
        while cause is not None and id(cause) not in visited:
            visited.add(id(cause))
            if isinstance(cause, GoogleSheetsReadUnavailable):
                break
            cause = cause.__cause__ or cause.__context__
        if not isinstance(cause, GoogleSheetsReadUnavailable):
            return False
        with self._lock:
            if self._stop.is_set():
                return True
            self._next_poll_at = utc_now() + interval
            self._set_health(("等待下一轮重试", "待命", "未核验", "已暂停"), "等待Google恢复")
        log.warning("Google read retry exhausted", extra={
            "runtime_reason": "GOOGLE_READ_RETRY_EXHAUSTED",
            "runtime_cause": type(cause.__cause__).__name__,
        })
        if self._v13_ledger_ready:
            self._notify_runtime_fault( self._cycle_id or self._run_id or "run",
                "GOOGLE_READ_RETRY_EXHAUSTED", at=utc_now(),
                cause_class=self._fault_cause_label(exc))
        else:
            self._alert_owner_of_login(stop_reason="Google表格等待恢复；程序未停止")
        self._notify()
        return True

    def _record_fault_diagnostic(self, reason, *, site=None, stage=None, cause_class=None,
            escalation="", external_effect="尚未确认", uncertainty="", impact="",
            next_retry_at=None, deferred=False, log_hint="runtime/logs/INSO_V1.3.log"):
        """Remember one Owner-facing fault record.  Never invents a cause."""

        from .fault_diagnostics import build_diagnostic
        now = utc_now()
        with self._lock:
            first = self._fault_first_seen.setdefault(reason, now)
            site_first = self._site_fault_since.get(site) if site else None
            if site_first is not None and site_first < first:
                first = site_first
            self._fault_last_seen[reason] = now
            count = self._fault_counts[reason] = self._fault_counts.get(reason, 0) + 1
            diagnostic = build_diagnostic(reason, site=site, stage=stage, cause_class=cause_class,
                first_seen=first, last_seen=now, occurrences=count,
                escalation=escalation, external_effect=external_effect,
                uncertainty=uncertainty, impact=impact, next_retry_at=next_retry_at,
                deferred=deferred, log_hint=log_hint)
            rest = tuple(item for item in self._faults if item.code != reason)
            self._faults = (diagnostic,) + rest[:11]
        return diagnostic

    def _resolve_faults_after_success(self, module):
        """Clear faults that a completed module has just disproved."""

        sites = {"inquiry": ("Google Sheets", "INSO", "Browser/CDP"),
                 "quotation": ("Google Sheets", "INSO", "Browser/CDP"),
                 "tp": ("Google Sheets",)}.get(module, ())
        with self._lock:
            still_out = set(self._site_outages)
        for site in sites:
            if site not in still_out:
                # A completed quotation proves generic INSO reads work; it is
                # not evidence that the pre-purchase query recovered. After a
                # restart the outage map is empty, so this is the path that used
                # to settle the still-blocked procurement incident.
                self._resolve_faults(
                    site=site,
                    skip_codes=(_PROCUREMENT_QUERY_FAULT,) if site == "INSO" else ())

    def _resolve_faults(self, *, site=None, reason=None, skip_codes=()):
        """Mark a recovered fault resolved and persist that evidence.

        The page must not show history as live, and a restart must not either:
        the same incident row that carries the diagnostic is settled here.
        ``skip_codes`` narrows a site-wide recovery to the faults it actually
        disproved, so one operation's success never closes another's incident.
        """

        settled = []
        with self._lock:
            updated, changed = [], False
            for item in self._faults:
                match = (reason is not None and item.code == reason) or (
                    reason is None and site is not None and item.site == site
                    and item.code not in skip_codes)
                if match and item.recovered_at is None:
                    item = replace(item, recovered_at=utc_now().isoformat(),
                                   phase="已恢复", next_retry_at=None)
                    settled.append(item)
                    changed = True
                updated.append(item)
            if changed:
                self._faults = tuple(updated)
        for item in settled:
            self._persist_fault_recovery(item)

    def _persist_fault_recovery(self, diagnostic):
        """Settle the durable incident that carries this diagnostic.

        Only the shared-runtime / same-site incident rows flip to inactive.
        Order alerts, holds and UNKNOWN/SENT outcomes are never touched here.

        A scoped run has standing only for the orders it was given: the same
        rule ``_site_recovered`` already applies must govern this path too, or a
        recovery here would close another order's incident and make the next
        real outage look "already recovered".
        """

        store = self._v12_store
        if store is None or not callable(getattr(store, "resolve_incidents", None)):
            return
        within = None
        if getattr(self, "_enforce_scope", False):
            scope = getattr(self, "_run_scope", None)
            within = frozenset(scope.inquiry_ids) if scope is not None else frozenset()
        modules = [module for module in ("business_runtime", diagnostic.site)
                   if isinstance(module, str) and module]
        for module in dict.fromkeys(modules):
            try:
                store.resolve_incidents(module, at=utc_now(),
                                        diagnostic_code=diagnostic.code,
                                        within=within)
            except (sqlite3.Error, V12DatabaseError) as error:
                log.warning("Fault recovery could not be persisted (%s)",
                            type(error).__name__)

    def _current_module_stage(self):
        """Which module was running when the fault fired (for the page)."""

        contexts = getattr(self, "_module_contexts", None) or ()
        return contexts[-1] if contexts else None

    def _fault_cause_label(self, exc):
        """A stable label for the page: exception class plus a machine reason code.

        Only a class name and an ``[A-Z_]`` style code are ever read; messages are
        where URLs, sheet titles and tokens hide.
        """

        node, deepest, visited = exc, None, set()
        while node is not None and id(node) not in visited:
            visited.add(id(node))
            deepest = node
            node = node.__cause__ or node.__context__
        if deepest is None:
            return None
        name = type(deepest).__name__
        code = getattr(deepest, "reason_code", None)
        if not (isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{2,63}", code)):
            # Some faults carry their stable sub-reason as the message itself
            # (e.g. ValueError("TAB_TARGET_ID_MISMATCH")); only our own codes match.
            marker = str(deepest).strip()
            code = marker if re.fullmatch(r"[A-Z][A-Z0-9_]{2,63}", marker) else None
        if code:
            return f"{name}({code})"
        return name

    def _fault_diagnostics(self) -> tuple:
        # GUI pure read: the tuple is replaced atomically by its writers, so the
        # projection never waits on the business lock.
        return self._faults

    def _hydrate_fault_diagnostics(self):
        """Load unresolved historical faults once, from the existing ledger rows."""

        if self._faults_hydrated:
            return
        store = self._v12_store
        if store is None or not callable(getattr(store, "recent_fault_diagnostics", None)):
            return
        self._faults_hydrated = True
        try:
            historical = store.recent_fault_diagnostics(12)
        except Exception:  # noqa: BLE001 - observation must never stop business
            log.debug("Historical fault projection unavailable")
            return
        if not historical:
            return
        with self._lock:
            known = {item.code for item in self._faults}
            restored = tuple(item for item in historical if item.code not in known)
            self._faults = self._faults + restored[:12 - len(self._faults)] if restored else self._faults
            # Restore the pre-purchase query clock from its own unresolved
            # incident, so a restart neither resets the 45-minute notice nor
            # silently cancels a notice that was already waiting to send.
            for item in historical:
                if (item.code == "INSO_INQUIRY_QUERY_WAITING_RECOVERY" and item.first_seen
                        and self._inquiry_query_blocked_at is None):
                    try:
                        self._inquiry_query_blocked_at = datetime.fromisoformat(item.first_seen)
                    except (TypeError, ValueError):
                        pass
                    break

    def accept_market_fault(self, fault):
        """Original owner consumes immutable actor fault via existing stop path.

        Port only: optional actors are not enabled in production composition.
        No worker calls this method or accesses Backend state directly.
        """
        from src.workflow.market_messages import MarketFault, MarketFaultScope
        if type(fault) is not MarketFault or fault.scope is not MarketFaultScope.GLOBAL_STOP:
            raise ValueError("MARKET_GLOBAL_FAULT_REQUIRED")
        error = PageTargetCleanupError(())
        error.reason, error.failure_classes = fault.reason, fault.exception_classes
        self._page_admission.invalidate(error)
        self._runtime_error(error)

    def _runtime_error(self, exc):
        # A page-cleanup fault hides which native call failed; without the chain
        # the next incident is undiagnosable from the log alone.
        log.warning("Production runtime worker failed (%s: %s)",
                    type(exc).__name__, _fault_detail(exc))
        with self._lock:
            site = _website_failure(exc)
            prolonged = (site is not None and site != "Browser/CDP"
                         and site in self._site_outages
                         and monotonic() - self._site_outages[site] >= 3 * 60 * 60)
            page_fault, candidate, visited = None, exc, set()
            while candidate is not None and id(candidate) not in visited:
                visited.add(id(candidate))
                if isinstance(candidate, (PageTargetCleanupError, OrderResourceOwnershipError)):
                    page_fault = candidate
                    break
                candidate = candidate.__cause__ or candidate.__context__
            self._state = RunState.GLOBAL_STOP if prolonged or page_fault is not None else RunState.MODULE_PAUSED
            cause = exc
            while cause is not None:
                if isinstance(cause, V12Fault):
                    break
                if isinstance(cause, (sqlite3.Error, V12DatabaseError, InsoAuthenticationError, ProductionConfigurationError)) or type(cause).__name__.startswith("GoogleSheets"):
                    break
                cause = cause.__cause__
            self._next_poll_at = None
            self._drain_due_on_stop.clear()
            with self._poll_gate:
                self._stop.set()
                actors = self._market_actors
                if actors is not None:
                    actors.request_stop()
            if isinstance(exc, ProductionConfigurationError):
                statuses = (
                    HealthItem("Google Sheets", "需要配置", "缺少生产数据源配置"),
                    HealthItem("Browser/CDP", "待命", "未启动"),
                    HealthItem("Credential", "需要配置", "缺少授权文件配置"),
                    HealthItem("Research", "待命", "等待生产配置"),
                )
            else:
                statuses = tuple(
                    HealthItem(name, "需要人工处理", "运行组件停止")
                    for name in self._components()
                )
            if isinstance(cause, V12Fault) and cause.reason in {
                "SHEETS_READ_UNAVAILABLE", "SHEETS_SCHEMA_UNAVAILABLE", "GOOGLE_SHEETS_UNAVAILABLE",
            }:
                statuses = (
                    HealthItem("Google Sheets", "需要人工处理", "读取或结构确认失败；网络/授权原因尚未确定"),
                    HealthItem("Browser/CDP", "已暂停", "随共享业务暂停，未确认独立故障"),
                    HealthItem("Credential", "未核验", "此次故障不能证明凭据失效"),
                    HealthItem("Research", "已暂停", "等待Google表格恢复"),
                )
            self._health = HealthReport(statuses, "需要人工处理")
        message = (
            "需要配置：请补齐本地生产数据源与授权文件"
            if isinstance(exc, ProductionConfigurationError)
            else "相关业务已暂停，请检查运行提示；程序不会自动重复提交。"
        )
        if site is not None:
            affected = site if site in self._components() else "Research"
            self._health = HealthReport(tuple(
                HealthItem(name, "连续三小时未恢复" if prolonged and name == affected else
                           "需要处理" if name == affected else "已暂停",
                           f"{site}必要业务操作未确认；未确认其他组件独立故障。")
                for name in self._components()), "连续三小时未恢复" if prolonged else "相关业务已暂停")
        if prolonged:
            message = f"{site}必要业务操作已连续三小时未恢复，已停止共享业务；未自动重复提交。"
        self._append_log("ERROR", message)
        self._notify()
        # A shared fault is not a failure of the last historical order.
        fault_inquiry = self._active_inso_inquiry
        reason = _UNCLASSIFIED_STOP_REASON
        cause = exc
        while cause is not None:
            if isinstance(cause, V12Fault):
                reason = cause.reason
                break
            if isinstance(cause, (sqlite3.Error, V12DatabaseError)):
                reason = "WORKFLOW_LEDGER_UNAVAILABLE"
                break
            if isinstance(cause, InsoAuthenticationError):
                reason = "INSO_AUTHENTICATION_REQUIRED"
                break
            if type(cause).__name__.startswith("GoogleSheets"):
                reason = "GOOGLE_SHEETS_UNAVAILABLE"
                break
            cause = cause.__cause__
        from src.workflow.notification_review import RUNTIME_SAFETY_REASONS
        safety_reason, candidate, visited = None, exc, set()
        while candidate is not None and id(candidate) not in visited:
            visited.add(id(candidate))
            if isinstance(candidate, V12Fault) and candidate.reason in RUNTIME_SAFETY_REASONS:
                safety_reason = candidate.reason
                break
            candidate = candidate.__cause__ or candidate.__context__
        if safety_reason is not None:
            reason = safety_reason  # A generic read wrapper must not erase the actual safety stop.
        if page_fault is not None:
            reason = page_fault.reason
        if prolonged and page_fault is None and safety_reason is None:
            reason = {"INSO": "INSO_OUTAGE_THREE_HOURS", "Google Sheets": "GOOGLE_OUTAGE_THREE_HOURS",
                      "IC.net": "IC_NET_OUTAGE_THREE_HOURS", "汇率网站": "FX_OUTAGE_THREE_HOURS"}[site]
        if not (isinstance(reason, str) and re.fullmatch(r"[A-Z_]{1,64}", reason)):
            # "V13_INTERNAL_FAILURE" cannot be recorded as-is (digits), so keep the
            # deepest code the chain can actually name instead of a generic sentinel
            # the notification review would reject.
            reason = _classified_stop_reason(exc)
        shared_fault = self._stop.is_set() and self._state in {RunState.GLOBAL_STOP, RunState.MODULE_PAUSED}
        self._runtime_stop_reason = reason
        safe_reason = reason if isinstance(reason, str) and re.fullmatch(r"[A-Z_]{1,64}", reason) else _UNCLASSIFIED_STOP_REASON
        root_cause, visited = exc, set()
        while root_cause.__cause__ is not None and id(root_cause) not in visited:
            visited.add(id(root_cause))
            root_cause = root_cause.__cause__
        log.warning("Runtime fault", extra={
            "runtime_reason": safe_reason, "runtime_cause": type(root_cause).__name__,
            "runtime_stage": _google_identity_stage(exc) if safe_reason == "GOOGLE_TAB_IDENTITY_UNCONFIRMED" else "",
            "runtime_chain": _failure_chain(exc) if safe_reason == "GOOGLE_TAB_IDENTITY_UNCONFIRMED" else "",
        })
        diagnostic = self._record_fault_diagnostic(reason, site=site,
            stage=self._current_module_stage(),
            cause_class=self._fault_cause_label(exc),
            escalation=("连续三小时未恢复，已停止共享业务" if prolonged else
                        "已停止共享业务；本次没有达到三小时升级门限"),
            external_effect=self._external_effect_state())
        # The canonical manual-login path already mailed this exact legacy pause.
        if (isinstance(exc, V12Fault) and exc.reason == "Research requires session repair"
                and self._inquiries and self._inquiries[-1] in self._manual_inquiries):
            return
        if not shared_fault and fault_inquiry not in self._manual_inquiries:
            self._record_fault_alert(fault_inquiry, "FAULT", reason)
        if (shared_fault or fault_inquiry is None) and self._v13_ledger_ready:
            try:
                self._notify_runtime_fault(self._run_id or "run",reason,at=utc_now(),
                                           diagnostic=diagnostic)
                self._run_notifications(utc_now())
            except (sqlite3.Error,V12DatabaseError):
                self._alert_owner_of_login(stop_reason=reason)
        elif self._purchase_completion is None or fault_inquiry is None:
            self._alert_owner_of_login(stop_reason=reason)

    def _external_effect_state(self) -> str:
        """What the write ledger can actually prove about pending external writes."""

        store = self._v12_store
        path = getattr(store, "database_path", None) if store is not None else None
        if path is None:
            return "尚未确认"
        try:
            from src.workflow.write_intents import SqliteWriteIntentJournal
            open_documents = SqliteWriteIntentJournal(path).open_documents()
        except Exception:  # noqa: BLE001 - an unreadable ledger is never "clean"
            return "写入台账不可读，外部写入结果尚未确认；不可盲目重试"
        if not open_documents:
            return "没有未结清的外部写入意图；本次未确认任何新的外部写入"
        return (f"仍有 {len(open_documents)} 个文档的写入结果未确认；"
                "这些写入不会自动重试，请先人工核对")

    def _record_fault_alert(self, inquiry_id, phase, reason):
        if isinstance(inquiry_id, str) and inquiry_id.startswith("tp_"):
            return  # TP has no V1 inquiry FK; site alerts use the nullable outbox.
        if self._purchase_completion is None or inquiry_id is None:
            return
        try:
            self._purchase_completion.notify(inquiry_id, phase, reason, at=utc_now())
            if self._v12_composition is not None:
                self._run_notifications(utc_now())
        except (sqlite3.Error, V12DatabaseError):
            self._state = RunState.MODULE_PAUSED
            self._stop.set()
            self._append_log("ERROR", "订单台账不可用，无法记录故障通知；全部共享业务已停止。")
            self._alert_owner_of_login(stop_reason="订单台账不可用；全部共享业务已停止")

    def _preparation_error(self, exc: ResearchPreparationError) -> None:
        """Fail closed for CDP setup without consuming a Research retry."""

        self._runtime_error(exc)
        self._release_idle_browser(force=True)

    def _manual_review(self, inquiry_id, remarks: str = "", *, notify=True):
        lower = remarks.casefold()
        if not any(site in lower for site in ("inso", "英索", "ic.net")):
            if self._purchase_completion is not None:
                self._record_fault_alert(inquiry_id, "SESSION", remarks)
            else:
                self._alert_owner_of_login(stop_reason=remarks, inquiry_id=inquiry_id)
            return
        site = "INSO" if "inso" in lower or "英索" in lower else "IC.net"
        reason = "INSO_AUTHENTICATION_REQUIRED" if site == "INSO" else "IC_NET_UNAVAILABLE"
        fault = V12Fault(FaultScope.GLOBAL_STOP, reason)
        if site == "INSO" and any(token in lower for token in (
                "需要人工验证", "验证码", "manual_verification", "credential_rejected",
                "session_identity_unverified", "session_stale", "没有可用的登录凭据",
                "captcha", "otp",
                "security_event", "credential", "verification", "interactive", "verified_session", "login_rejected",
                # Measured 2026-11-26: the guard could not prove the page it had
                # landed on because the ERP moved its login and list URLs. That
                # is a session failure the Owner must hear about -- it used to
                # fall outside every token here, so the program wrote one local
                # log line and stayed "alive" for a day with nothing processed.
                "authenticated_shell_unavailable", "login_page_unavailable")):
            self._site_manual_wait.add(site)
        with self._lock:
            self._manual_inquiries.add(inquiry_id)
        if not self._defer_website_poll(fault, timedelta(minutes=15), notify=False):
            self._runtime_error(fault)
            return
        message = (f"{site}暂不可用，程序等待恢复；需要验证时请在原Chrome完成，未停止轮询。"
                   if not self._stop.is_set() else f"{site}验证待处理；本次运行已按用户要求停止。")
        self._append_log("WARNING", message)
        if notify:
            if site == "INSO" and site in self._site_manual_wait:
                self._notify_runtime_fault(self._cycle_id or "manual-login", "INSO_AUTHENTICATION_REQUIRED", at=utc_now())
            if self._purchase_completion is not None:
                self._record_fault_alert(inquiry_id, "SESSION", reason)
            else:
                self._alert_owner_of_login(stop_reason=f"{site}等待恢复；程序未停止", inquiry_id=inquiry_id)

    def _alert_owner_of_login(self, *, stop_reason: str, inquiry_id: str | None = None) -> None:
        # No direct send_operator_alert bypass; unverified diagnostics stay local.
        self._append_log("WARNING", "业务需要核实；请查看原程序提示。尚无可靠邮件证据，未外发猜测性告警。")

    def _check_operation_progress(self):
        def excluded():
            return self._closed or self._owner_stop_requested or self._stop.is_set()
        def trip():
            if excluded():
                return False
            self._runtime_stop_reason = "PROGRAM_OPERATION_STALLED"
            self._state = RunState.GLOBAL_STOP
            self._next_poll_at = None
            self._stop.set()  # Admission stops; no browser lease or UNKNOWN is released.
            return True
        incident = self._operation_progress.check(excluded=excluded, trip=trip)
        if incident is not None:
            log.warning("Automatic operation made no verified progress", extra={"runtime_reason":"PROGRAM_OPERATION_STALLED"})
            if self._v13_ledger_ready:
                self._notify_runtime_fault(self._run_id or "run", "PROGRAM_OPERATION_STALLED", at=utc_now())
            self._append_log("ERROR", "程序的一次操作长时间未完成确认，后续自动任务已暂停；请核对本轮结果，勿重复提交。")

    def _refresh(self):
        self._check_operation_progress()
        if not self._store:
            return
        self._refresh_history()
        items = {i.inquiry_id: i for i in self._store.all_items()}
        ids = [i for i in self._inquiries if i in items][-1000:]
        history_by_id = {order.inquiry_id: order for order in self._history}
        results = []
        for key in ids:
            item = items[key]
            historical = history_by_id.get(key)
            status = {
                WorkflowStatus.COMPLETED: (
                    OrderStatus.PARTIAL
                    if item.research_status == "PARTIAL_SUCCESS"
                    else OrderStatus.COMPLETED
                ),
                WorkflowStatus.MANUAL_REVIEW: OrderStatus.ERROR,
                WorkflowStatus.FAILED: OrderStatus.ERROR,
            }.get(item.status, OrderStatus.PENDING)
            if key in self._manual_inquiries:
                status = OrderStatus.ERROR
            results.append(
                Order(
                    key,
                    historical.model if historical else item.mpn,
                    historical.brand if historical else item.brand,
                    historical.quantity if historical else item.quantity,
                    historical.stock_label if historical else "待验证",
                    historical.min_reference_price if historical else None,
                    historical.total_price if historical else None,
                    status,
                    historical.sources if historical else (),
                    historical.remark if historical else _operator_remark(item.last_error),
                    self._run_id or "",
                    historical.importance if historical else item.importance_raw,
                    historical.processed_at if historical else None,
                )
            )
        with self._lock:
            self._results = tuple(results) + tuple(self._v13_unbound.values())
        self._cache_workbench(items=items)

    def _refresh_history(self, *, force=False):
        if not self._excel:
            return
        try:
            stat = self._excel.stat() if self._excel.is_file() else None
            fingerprint = (stat.st_mtime_ns, stat.st_size) if stat else None
        except OSError:
            fingerprint = None
        with self._lock:
            if not force and fingerprint == self._history_fingerprint:
                return
        try:
            records = ResearchExcelOutput(self._excel).read_history()
        except Exception as exc:  # noqa: BLE001 - history display must not stop runtime
            log.warning("Research history unavailable (%s)", type(exc).__name__)
            with self._lock:
                self._history_fingerprint = fingerprint
            return
        status_map = {
            "SUCCESS": OrderStatus.COMPLETED,
            "PARTIAL_SUCCESS": OrderStatus.PARTIAL,
            "EXCEPTION": OrderStatus.ERROR,
            "MANUAL_REVIEW_REQUIRED": OrderStatus.ERROR,
            "RETRYABLE_FAILURE": OrderStatus.ERROR,
        }
        orders = tuple(
            Order(
                inquiry_id=record.inquiry_id,
                model=record.mpn or "",
                brand=record.brand,
                quantity=_integer(record.quantity, 0),
                stock_label=record.stock_label or "待验证",
                min_reference_price=_decimal(record.market_reference),
                total_price=_decimal(record.estimated_total),
                status=status_map.get(record.research_status, OrderStatus.UNKNOWN),
                sources=tuple(SourceDetail(name, value) for name, value in record.source_values),
                remark=record.remarks or "",
                importance=record.importance_raw,
                processed_at=record.processed_at,
            )
            for record in records[:1000]
        )
        with self._lock:
            self._history = orders
            self._history_fingerprint = fingerprint

    def get_status(self):
        with self._lock:
            items = self._store.all_items() if self._store else ()
            known_ids = {item.inquiry_id for item in items}
            return RunSession(
                self._run_id,
                self._state,
                self._started,
                self._stopped,
                len(self._poll_inquiries),
                sum(inquiry in self._poll_quotation_completed or
                    (inquiry in known_ids and self._business_completed(inquiry))
                    for inquiry in self._poll_inquiries),
                int(self._active_inso_inquiry is not None or self._manual_busy),
                sum(
                    i.status in (WorkflowStatus.QUEUED, WorkflowStatus.RETRY_WAIT)
                    for i in items
                ),
                self._next_poll_at if self._state in {RunState.RUNNING, RunState.QUOTATION_RUNNING} else None,
                self._row_cooldown_until,
                new_orders=self._dashboard_counts.new_orders if self._dashboard_counts else None,
                awaiting_quotation=self._dashboard_counts.awaiting_quotation if self._dashboard_counts else None,
                overdue_quotation=self._dashboard_counts.overdue_quotation if self._dashboard_counts else None,
            )

    def _closed_retry_wait(self, seconds):
        """Existing closed-page retry delay; progress other modules meanwhile."""
        if self._continuation_pump is None:
            return self._stop.wait(seconds)
        if not self._module_contexts:
            raise OrderResourceOwnershipError()
        runtime, module = self._module_runtime, self._module_contexts[-1]
        runtime.yield_module_resource(module)
        try:
            deadline = monotonic() + seconds
            while not self._stop.is_set() and monotonic() < deadline:
                self._continuation_pump()
                clear = getattr(self._continuation_reader, "clear_discovery_snapshot", None)
                if clear is not None:
                    clear()
                self._stop.wait(min(0.05, max(0, deadline-monotonic())))
            return self._stop.is_set()
        finally:
            if not runtime.module_resource_failed:
                runtime.resume_module_resource(module)

    def _wait_between_rows(self, seconds):
        """Expose the existing interruptible row wait without changing its policy."""
        with self._lock:
            self._row_cooldown_until = utc_now() + timedelta(seconds=seconds)
        self._observation.wait("inquiry", "订单间安全等待")
        try:
            if self._continuation_pump is not None:
                return self._closed_retry_wait(seconds)
            if self._module_runtime is not None and self._module_execute is not None:
                runtime = self._module_runtime
                runtime.yield_module_resource("inquiry")
                deadline = monotonic() + seconds
                try:
                    with self._background_research_budget.closed_row():
                        while not self._stop.is_set() and monotonic() < deadline:
                            other = runtime.claim_due_module(exclude=("inquiry",))
                            if other is not None:
                                self._run_independent_job(other)
                                if self._manual_reader is not None:
                                    self._manual_reader.clear_discovery_snapshot()
                            else:
                                self._stop.wait(min(0.25, max(0, deadline-monotonic())))
                        return self._stop.is_set()
                finally:
                    if not runtime.module_resource_failed:
                        runtime.resume_module_resource("inquiry")
            return self._stop.wait(seconds)
        finally:
            with self._lock:
                self._row_cooldown_until = None
                self._row_loan_ready = False
            self._observation.finish_stage("inquiry")

    def _business_completed(self, inquiry_id):
        if self._v12_store is None:
            return False
        try:
            state = self._v12_store.business_state(inquiry_id)
        except KeyError:
            return False
        if state.value == "PURCHASE_EXCEPTION":
            try:
                if self._v12_store.purchase_state(inquiry_id) in {
                    PurchaseOutcome.UNKNOWN_WRITE_OUTCOME, PurchaseOutcome.MANUAL_REVIEW,
                    PurchaseOutcome.READ_ONLY_RECONCILIATION_REQUIRED,
                }:
                    return False
            except KeyError:
                pass
        return state.value in {"PURCHASE_RECORDED", "DUPLICATE_STOPPED", "INVALID_INPUT_SKIPPED",
            "SUBMIT_UNCONFIRMED", "STATUS_WRITE_PENDING", "RESEARCH_FAILED", "PURCHASE_EXCEPTION",
            "SOURCE_CHANGED", "HUMAN_COMPLETED"}

    def get_current_run_results(self):
        with self._lock:
            from .tp_composition import tp_display_orders
            return self._results + tp_display_orders(self._tp)

    def _tp_key(self, row_key):
        if row_key.startswith("tp_"):
            return row_key
        from src.workflow.tp_research import task_key
        identity = self._store.get_by_inquiry_id(row_key).record_identity
        return task_key(identity.worksheet.spreadsheet, identity.worksheet.worksheet, identity.row_position)

    def get_result_history(self):
        with self._lock:
            from .tp_composition import tp_display_orders
            return tuple(replace(order, **self._source_overrides[order.inquiry_id])
                if order.inquiry_id in self._source_overrides else order for order in self._history) + tp_display_orders(self._tp)

    def _inquiry_brief_snapshot(self, brief, worksheet):
        from src.sheets.google_reader import GoogleSheetsReadUnavailable
        from src.sheets.tp_brief import TpLocalError
        try:
            return brief.read_discovery(worksheet.spreadsheet)
        except (GoogleSheetsReadUnavailable, TpLocalError):
            # Optional order-date evidence is unavailable. Only an already-bound
            # immutable intake may supply an explicitly approximate fallback.
            log.warning("Inquiry date source unavailable; exact existing intake fallback only")
            return ()

    def _current_mail_source(self, inquiry_id, now, *, module="quotation", manual=False, persistent=False, deadline=None):
        from src.sheets.worksheet_schema import worksheet_schema
        from src.workflow.automatic_admission import age_reason, source_date
        if self._store is None or inquiry_id is None:
            return None
        try:
            item = (self._store.get_by_inquiry_id(inquiry_id) if deadline is None else
                    self._store.get_by_inquiry_id(inquiry_id, timeout=0.1, deadline=deadline))
        except KeyError:
            return None
        observed = self._source_projection.snapshot(item.record_identity.worksheet, blocking=deadline is None)
        if observed is None or (not timedelta(0) <= now-observed[1] <= timedelta(minutes=15)):
            return None
        rows = observed[0]
        from src.workflow.v13_quotation import expected_source_brand
        schema = worksheet_schema(item.record_identity.worksheet.worksheet)
        matches = []
        for row in rows:
            if deadline is not None and monotonic() >= deadline:
                return None
            if (row.row_position == item.record_identity.row_position
                    and row.cells.get(schema.model_column) == item.mpn
                    and row.cells.get(schema.quantity_column) == item.quantity
                    and row.cells.get(schema.brand_column) == expected_source_brand(item)):
                matches.append(row)
        if len(matches) != 1:
            return None
        row = matches[0]
        if row.cells.get(schema.status_column) not in {"未发", "发给采购", "采购已报价", "已报价给客户"}:
            return None
        # Cached Brief was obtained through the original source owner only.
        brief = getattr(self, "_mail_brief", None)
        if brief and deadline is not None:
            bounded = getattr(brief, "cached_lines_bounded", None)
            if not callable(bounded):
                return None
            lines = bounded(item.record_identity.worksheet.spreadsheet, deadline=deadline)
        else:
            lines = brief.cached_lines(item.record_identity.worksheet.spreadsheet) if brief else ()
        value, origin = source_date(item.record_identity, row, lines, lambda: item.created_at,
                                    recorded_source_date=getattr(item, "source_order_date", None), as_of=now)
        if deadline is not None and monotonic() >= deadline:
            return None
        if not manual and age_reason(value, now, module=module):
            return None
        return item, row, observed[1], origin, value

    def _no_quote_event(self, inquiry_id, now, *, manual=False):
        """Only a recent, unresolved, durably confirmed no-price result."""
        from src.workflow.automatic_admission import age_reason
        item = self._store.get_by_inquiry_id(inquiry_id)
        if (item.status.value != "FAILED" or item.research_status != "EXCEPTION"
                or item.last_error != "NO_MATCHING_PRODUCT"
                or self._v12_store.business_state(inquiry_id).value != "RESEARCH_FAILED"
                or not manual and age_reason(item.created_at, now, module="inquiry")):
            return None
        try:
            self._v12_store.purchase_state(inquiry_id)
        except KeyError:
            pass
        else:
            return None
        events = self._v12_store.event_history(inquiry_id)
        if any(e.event_type in {EventType.SAVE_DISPATCH_ARMED, EventType.SAVE_CLICK_COMPLETED,
                               EventType.SAVE_OUTCOME_UNKNOWN, EventType.PURCHASE_DATA_SAVED} for e in events):
            return None
        failures = [e for e in events if e.event_type is EventType.RESEARCH_FAILED]
        if not failures or age_reason(failures[-1].occurred_at, now, module="inquiry"):
            return None
        return failures[-1]

    def _pre_submit_failure_event(self, inquiry_id, now, *, manual=False):
        from src.workflow.automatic_admission import age_reason
        item = self._store.get_by_inquiry_id(inquiry_id)
        if (self._v12_store.business_state(inquiry_id).value != "PURCHASE_EXCEPTION"
                or not manual and age_reason(item.created_at, now, module="inquiry")):
            return None
        try:
            if self._v12_store.purchase_state(inquiry_id) is not PurchaseOutcome.VALIDATION_FAILED:
                return None
        except KeyError:
            return None
        events = self._v12_store.event_history(inquiry_id)
        if any(e.event_type in {EventType.SAVE_DISPATCH_ARMED, EventType.SAVE_CLICK_COMPLETED,
                               EventType.SAVE_OUTCOME_UNKNOWN, EventType.PURCHASE_DATA_SAVED} for e in events):
            return None
        failures = [e for e in events if e.event_type is EventType.AI_RECOGNITION_MISMATCH
                    and e.reason_code is ReasonCode.AI_RECOGNITION_MISMATCH]
        return failures[-1] if failures and age_reason(failures[-1].occurred_at, now, module="inquiry") is None else None

    def _fault_evidence(self, inquiry_id, reason, *, at, event, module="inquiry", manual=False):
        manual = manual or getattr(self, "_owner_single_order", None) == inquiry_id
        from src.workflow.automatic_admission import binding_key
        business_module = module if module in {"inquiry", "quotation", "tp"} else "inquiry"
        current = self._current_mail_source(inquiry_id, at, module=business_module, manual=manual)
        if current is None:
            return None
        no_quote = self._no_quote_event(inquiry_id, at, manual=manual) if reason == "NO_MATCHING_PRODUCT" else None
        if reason == "NO_MATCHING_PRODUCT":
            from src.sheets.worksheet_schema import worksheet_schema
            status = current[1].cells.get(worksheet_schema(current[0].record_identity.worksheet.worksheet).status_column)
            if no_quote is None or status != "未发":
                return None
            event = no_quote.event_id
        pre_submit = self._pre_submit_failure_event(inquiry_id, at, manual=manual) if reason == "AI_RECOGNITION_MISMATCH" else None
        if reason == "AI_RECOGNITION_MISMATCH":
            from src.sheets.worksheet_schema import worksheet_schema
            if pre_submit is None or current[1].cells.get(worksheet_schema(current[0].record_identity.worksheet.worksheet).status_column) != "未发":
                return None
            event = pre_submit.event_id
        category = "business_confirmed" if reason in {"MODEL_DIFFERENCE_CONFIRMED", "SOURCE_STATUS_NOT_UPDATED", "NO_MATCHING_PRODUCT", "AI_RECOGNITION_MISMATCH"} else "unknown_write" if reason in {"UPDATE_RESULT_UNCONFIRMED", "SAVE_OUTCOME_UNKNOWN", "UNKNOWN_WRITE_OUTCOME"} else "manual_login"
        if category == "manual_login" and reason not in {"INSO_AUTHENTICATION_REQUIRED", "MANUAL_VERIFICATION_REQUIRED", "CREDENTIAL_REJECTED", "SHEETS_AUTH_UNAVAILABLE"}:
            return None
        proof = {"incident_key": f"{module}:{inquiry_id}:{reason}:{event}", "category": category,
                    "inquiry_id": inquiry_id, "module": module, "reason_code": reason, "active": True,
                    "source_binding": binding_key(current[0].record_identity),
                    "current_business": True, "needs_owner": True, "verified": True,
                    "verified_at": at.isoformat(), "original_event": event, "manual": manual,
                    "last_success": current[2].isoformat(), "date_source": current[3],
                    "inquiry_day": str(current[4]), "business_module": business_module,
                    "action": ("写入待人工核实，原订单被保护不会自动重做；请在原页面核对。" if category == "unknown_write"
                            else "请在原Chrome完成已确认的登录或人工验证；不要重发采购。"),
                    "uncertainty": "外部写入结果尚未确认" if category == "unknown_write" else "登录完成后的业务结果尚未核实"}

        if no_quote is not None:
            proof.update(research_status="EXCEPTION", no_quote_confirmed=True, purchase_absent=True,
                research_recorded_at=no_quote.occurred_at.isoformat(),
                action="请人工跟进可用报价并决定后续处理；本单未发采购。",
                uncertainty="最近一次调研未取得有效报价，不代表型号错误或网站故障。",
                legacy_commands=[f"purchase-exception:{inquiry_id}:RESEARCH:NO_MATCHING_PRODUCT"])
        if pre_submit is not None:
            proof.update(pre_submit_confirmed=True, purchase_outcome="VALIDATION_FAILED", dispatch_absent=True,
                action="请核对保留的录单页面及订单；校验通过后使用原单手工重跑。",
                uncertainty="录单未完成，未发采购；不据此认定网站故障。")
        return proof

    def _notify_runtime_fault(self, key, reason, *, at, diagnostic=None, cause_class=None):
        from src.sheets.worksheet_schema import worksheet_schema
        from src.workflow.automatic_admission import binding_key
        inquiry = self._active_inso_inquiry
        manual_site = {"INSO_AUTHENTICATION_REQUIRED": "INSO", "IC_NET_VERIFICATION_REQUIRED": "IC.net"}.get(reason)
        manual_login = manual_site is not None and manual_site in self._site_manual_wait
        sites = {"GOOGLE": "Google Sheets", "INSO": "INSO", "IC_NET": "IC.net", "FX": "汇率网站", "BROWSER": "Browser/CDP"}
        site = next((value for code, value in sites.items() if reason.startswith(code+"_")), None)
        if reason == "GOOGLE_READ_RETRY_EXHAUSTED":
            site = "Google Sheets"
        if reason.startswith("CDP_PAGE_"):
            # A page-resource stop is a Browser/CDP fault: without this the record
            # has no site, so no successful module could ever settle it and the
            # page would keep a stale red fault across restarts.
            site = "Browser/CDP"
        proof = None
        from src.workflow.notification_review import RUNTIME_SAFETY_REASONS
        if (not manual_login and self._runtime_stop_reason == reason
                and not self._closed and not self._owner_stop_requested
                and self._stop.is_set() and self._run_id
                and self._state in {RunState.GLOBAL_STOP, RunState.MODULE_PAUSED}):
            stalled = reason == "PROGRAM_OPERATION_STALLED"
            internal_fault = reason not in RUNTIME_SAFETY_REASONS
            actual_reason = reason if re.fullmatch(r"[A-Z_]{1,64}", reason) else _UNCLASSIFIED_STOP_REASON
            browser_fault = reason.startswith("CDP_PAGE_")
            auth_fault = reason == "GOOGLE_AUTHENTICATION_REQUIRED"
            stop_key = "program-safety-stop:"+("operation-progress" if stalled else "runtime-operation" if internal_fault else "google-login" if auth_fault else "browser-operation" if browser_fault else "google-operation")
            proof = {"incident_key": stop_key,
                "category": "runtime_stop", "module": "business_runtime",
                "reason_code": "PROGRAM_SAFETY_PAUSED",
                "stop_reason": "PROGRAM_INTERNAL_STOP" if internal_fault else reason,
                "actual_stop_reason": actual_reason,
                "stall_generation": self._operation_progress.stalled.generation if stalled and self._operation_progress.stalled else None,
                "run_id": self._run_id, "stop_state": self._state.name, "halted": True,
                "active": True, "current_business": True, "verified": True,
                "needs_owner": True, "verified_at": at.isoformat(),
                "original_event": stop_key,
                "action": ("请检查原程序暂停提示及本轮最终结果；保留浏览器和未知写入保护，不要重发采购或报价。" if stalled else
                    "请检查原程序停止提示；保留现有业务记录及浏览器会话，不要重复采购或报价。" if internal_fault else
                    "请核对原Chrome中的Google登录或访问权限及原程序暂停提示，恢复后再启动业务；不要重发采购或报价。" if auth_fault else
                    "请核对原程序的浏览器资源暂停提示；保留所有人工页面和登录会话，不要重复提交。" if browser_fault else
                    "请检查原程序暂停提示及Google操作页；保留人工页面，不要重发采购或报价。"),
                "uncertainty": ("一次操作曾长时间未完成确认，程序已停止派发后续任务；这不表示在途操作已取消。不能据此判断Google整体不可用或任何订单写入成功、失败。" if stalled else
                    "自动业务已停止，具体内部原因待核对；不能据此判断Google整体不可用，也未据此判定任何订单写入结果。" if internal_fault else
                    "程序未能通过Google登录或访问权限核验，已停止自动业务；不能据此判断Google整体不可用，未据此判定任何订单写入结果。" if auth_fault else
                    "尚不能确认专属页面创建、身份或收口；不能据此判断Google整体不可用，也不能推断订单写入成功或失败。") }
            if diagnostic is not None and (reason.startswith("INSO_PURCHASE_")
                    or reason in {"CDP_PAGE_PROTECTED", "CDP_PAGE_REATTACH_UNCONFIRMED"}):
                proof["action"] = diagnostic.action
                proof["uncertainty"] = "当前订单未进入采购草稿。其他在途业务的写入结果仍以台账为准。"
        elif manual_login:
            proof = self._fault_evidence(inquiry, reason, at=at, event="native-manual-login", module="INSO") if manual_site == "INSO" else None
            if (proof is None and self._v13_ledger_ready and self._run_id and not self._closed and not self._owner_stop_requested
                    and self._state in {RunState.RUNNING, RunState.QUOTATION_RUNNING, RunState.MANUAL_REVIEW,
                                        RunState.MODULE_PAUSED, RunState.GLOBAL_STOP}):
                proof = {"incident_key": f"{manual_site}:verified-unbound-manual-login", "category": "runtime_login",
                    "module": manual_site, "reason_code": reason, "run_id": self._run_id,
                    "original_event": "native-manual-login", "active": True, "current_business": True,
                    "needs_owner": True, "verified": True, "verified_at": at.isoformat(),
                    "manual_verification_confirmed": True,
                    "action": f"请在原Chrome完成已确认的{manual_site}登录或人工验证；不要重复提交采购。",
                    "uncertainty": "相关来源操作尚未恢复；不能据此推断任何订单已发送或失败。"}
        elif site and (reason.endswith(("WAITING_RECOVERY", "OUTAGE_THREE_HOURS")) or reason == "GOOGLE_READ_RETRY_EXHAUSTED"):
            # The pre-purchase query has its own identity and its own clock: a
            # later INSO read succeeding must not look like its recovery.
            procurement_query = reason == "INSO_INQUIRY_QUERY_WAITING_RECOVERY"
            incident_key = (f"program-blocked:{site}:procurement-query"
                            if procurement_query else f"program-blocked:{site}")
            # How long *this* outage has lasted, from the moment the site first
            # failed. Cycle counts cannot stand in for it: inquiry and quotation
            # carry different cycle ids, so the same quarter hour can contribute
            # two occurrences and "three cycles" could mean twenty minutes.
            blocked_since = ((self._inquiry_query_blocked_at
                              or self._site_fault_since.get(site))
                             if procurement_query
                             else self._site_fault_since.get(site)) or at
            if site == "Browser/CDP":
                # A stuck browser stops every browser task at once, so the
                # affected business is the program, not one order. Gating this on
                # a pending purchase order made the notice impossible exactly when
                # only quotation work (or nothing) was waiting.
                proof = {"incident_key": incident_key,
                    "category": "resource_stop", "module": site, "business_module": "browser",
                    "reason_code": "PROGRAM_OPERATION_BLOCKED",
                    "original_event": incident_key,
                    "blocked_since": blocked_since.isoformat(),
                    "current_business": True, "verified": True,
                    "action": ("请关闭该 Chrome 的窗口（不必强杀进程，程序会自行重连），"
                               "不要更换浏览器配置或另开 Chrome；恢复后本轮会继续，不要重发采购。"),
                    "uncertainty": "浏览器通道本轮不可用；不能据此判断Google整体不可用，也未据此判定任何订单写入结果。"}
            elif reason != "INSO_INQUIRY_QUERY_WAITING_RECOVERY":
                # Only a previously bound active task can establish affected business.
                # Read failures are not evidence that Google as a whole is unavailable.
                # RFQ-021-R4: the incident record itself is program-wide, but its
                # per-order proof must not attach to an order this run was not asked
                # to touch -- that would be an event/alert on out-of-scope history.
                candidates = [i for i in self._store.all_items()
                    if i.status.value in {"QUEUED", "RETRY_WAIT", "RESEARCHING"}
                    and self._order_in_scope(i.inquiry_id)] if self._store else []
                for item in candidates:
                    current = self._current_mail_source(item.inquiry_id, at, module="inquiry", persistent=True)
                    if current is not None and current[1].cells.get(worksheet_schema(item.record_identity.worksheet.worksheet).status_column) == "未发":
                        proof = {"incident_key": incident_key, "inquiry_id": item.inquiry_id,
                            "category": "persistent_stop", "module": site, "business_module": "inquiry",
                            "source_binding": binding_key(item.record_identity),
                            "inquiry_day": str(current[4]), "reason_code": "PROGRAM_OPERATION_BLOCKED",
                            "original_event": incident_key, "last_success": current[2].isoformat(),
                            "current_business": True, "verified": True, "uncertainty": "当前订单来源已在本轮核实；无法据此判断Google整站可用性",
                            "action": "请检查原程序的读取/授权提示，并核对受保护订单；不要重发采购。"}
                        break
            if proof is None and site == "INSO":
                # Keep the established program-level incident when there is no
                # verified per-order evidence, or the blocked action is a read.
                proof = {"incident_key": incident_key,
                    "category": "resource_stop", "module": site, "business_module": "inquiry",
                    "reason_code": "PROGRAM_OPERATION_BLOCKED",
                    "original_event": incident_key,
                    "blocked_since": blocked_since.isoformat(),
                    "procurement_query": procurement_query,
                    "current_business": True, "verified": True,
                    "action": ("请确认程序使用的 Chrome 能正常打开 ERP 页面并保持登录；"
                               "程序会自动重试，恢复后本轮继续，不要重发采购。"),
                    "uncertainty": (
                        "采购前 ERP 查询重试耗尽，具体出错环节待核对；查询失败未触发提交。"
                        if reason == "INSO_INQUIRY_QUERY_WAITING_RECOVERY"
                        else "ERP 页面/会话本轮不可用；不能据此判断任何订单写入成功或失败。")}
            if proof is not None:
                # Browser/CDP is a wait-only site: it is excluded from the
                # three-hour escalation on purpose, so without this line it could
                # never tell anyone. It stayed silent through a 2h21m stall on
                # 2026-11-22 while the Owner had to notice by himself.
                # The hold-back is the outage duration, not a cycle count: see
                # _BROWSER_BLOCK_NOTICE_AFTER.
                proof.update(active=True, verified_at=at.isoformat(), retries_exhausted=True,
                             needs_owner=(reason.endswith("OUTAGE_THREE_HOURS")
                                          or (proof.get("category") == "resource_stop")))
        # One durable, Owner-readable record per fault.  It rides the existing
        # incident row instead of a second, divergent state store.
        if diagnostic is None:
            diagnostic = self._record_fault_diagnostic(reason, site=site,
                cause_class=cause_class,
                escalation="已自动推迟本轮，等待下一轮重试" if not self._stop.is_set()
                           else "业务已停止等待人工处理",
                external_effect=self._external_effect_state())
        if proof is not None:
            proof["diagnostic"] = diagnostic.to_dict()
        notify_runtime_fault(self._v12_store, key, reason, at=at, evidence=proof,
                             occurrence=self._cycle_id or key)

    def _notify_model_difference(self, result, source_model, *, at):
        proof = self._fault_evidence(result.inquiry_id, "MODEL_DIFFERENCE_CONFIRMED", at=at,
                                     event="model-difference", module="quotation")
        notify_quotation_model_difference(self._v12_store, result, source_model, at=at, evidence=proof)

    def _notify_quote_intervention(self, result, event):
        from .v13_integration import notify_quote_intervention

        if self._order_in_scope(result.inquiry_id):
            notify_quote_intervention(self._v12_store, result, event, at=utc_now())

    def _notify_quotation(self, result, key, episode, *, at):
        reason = result.row_error_reason.value if result.row_error_reason else None
        event = f"{key}:{episode}"
        is_popup_timeout = (reason == "UPDATE_RESULT_UNCONFIRMED"
                            and getattr(result, "popup_timeout", False))
        proof = (self._fault_evidence(result.inquiry_id, reason, at=at,
                    event=event, module="quotation") if not is_popup_timeout and reason in {
                    "UPDATE_RESULT_UNCONFIRMED", "SOURCE_STATUS_NOT_UPDATED"} else None)
        if (is_popup_timeout
                and getattr(result, "effect_uncertain", False) and result.inquiry_id
                and self._v12_store.quotation_event_active(result.inquiry_id, event, reason)
                and self._v12_store.unknown_write_active(result.inquiry_id, event)):
            proof = {"incident_key": f"quotation:{result.inquiry_id}:{reason}:{event}",
                     "category": "unknown_write", "inquiry_id": result.inquiry_id,
                     "module": "quotation", "reason_code": reason, "active": True,
                     "current_business": True, "needs_owner": True, "verified": True,
                     "verified_at": at.isoformat(), "original_event": event,
                     "quote_popup_timeout": True,
                     "action": "核对该笔报价更新结果，不要重复提交。",
                     "uncertainty": "点击更新后等待一分钟仍未出现结果弹窗。"}
        if proof is not None:
            proof["legacy_commands"] = [f"v13:{key}:{episode}:{reason}"]
        return notify_quotation(self._v12_store, result, key, episode, at=at, evidence=proof)

    def _review_current_mail(self, command, now):
        import json
        if (command.command_id.startswith("business-supplement:")
                or json.loads(command.review or "{}").get("business_supplement")):
            return "BUSINESS_SUPPLEMENT_DISABLED"
        if command.command_id.startswith("mail-research:") or json.loads(command.review or "{}").get("module") == "mail_research":
            return "CURRENT_REVIEW_PENDING"
        allowed = {"linan229@qq.com", "shawn@inso-hk.com"}
        if self._v12_adapters is not None:
            allowed.update(r.address.strip().casefold() for r in self._v12_adapters.recipients)
        if any(r.address.strip().casefold() not in allowed for r in command.recipients):
            return "RECIPIENT_NOT_CONFIGURED"
        proof = json.loads(command.review or "{}")
        if proof.get("category") == "quote_intervention":
            from .v13_integration import review_quote_intervention

            return review_quote_intervention(self._v12_store, self._store, command, proof)
        if proof.get("category") == "runtime_login":
            if (self._closed or self._owner_stop_requested or proof.get("run_id") != self._run_id
                    or proof.get("module") not in self._site_manual_wait
                    or self._state not in {RunState.RUNNING, RunState.QUOTATION_RUNNING, RunState.MANUAL_REVIEW,
                                           RunState.MODULE_PAUSED, RunState.GLOBAL_STOP}
                    or {r.address.strip().casefold() for r in command.recipients} != {"linan229@qq.com"}):
                return "EVENT_NOT_CURRENT"
            return None
        if proof.get("category") == "runtime_stop":
            if proof.get("stop_reason") == "PROGRAM_OPERATION_STALLED" and (
                    self._operation_progress.stalled is None or
                    proof.get("stall_generation") != self._operation_progress.stalled.generation):
                return "EVENT_NOT_CURRENT"
            if (self._closed or self._owner_stop_requested or proof.get("run_id") != self._run_id
                    or (proof.get("stop_reason") != self._runtime_stop_reason
                        if proof.get("stop_reason") != "PROGRAM_INTERNAL_STOP" else
                        proof.get("actual_stop_reason") != (self._runtime_stop_reason if isinstance(self._runtime_stop_reason, str)
                            and re.fullmatch(r"[A-Z_]{1,64}", self._runtime_stop_reason) else _UNCLASSIFIED_STOP_REASON))
                    or not self._stop.is_set()
                    or self._state not in {RunState.GLOBAL_STOP, RunState.MODULE_PAUSED}
                    or {r.address.strip().casefold() for r in command.recipients} != {"linan229@qq.com"}):
                return "EVENT_NOT_CURRENT"
            return None
        if command.kind is NotificationKind.TP_RESEARCH:
            from src.workflow.automatic_admission import age_reason
            from src.workflow.tp_research import load_order
            if self._tp is None:
                return "CURRENT_REVIEW_PENDING"
            matches = [r for r in self._tp.store.rows() if r["command_id"] == command.command_id]
            if len(matches) != 1:
                return "SOURCE_IDENTITY_UNVERIFIED"
            order = load_order(matches[0]["order_json"])
            proof = json.loads(command.review) if command.review else {}
            manual = proof.get("manual") is True and proof.get("owner_request") == command.command_id
            if not manual and age_reason(order.rfq_date, now, module="tp"):
                return "ORDER_AGE_EXCLUDED"
            from src.sheets import WorksheetIdentity
            from src.sheets.tp_brief import bind_tp_order
            source = WorksheetIdentity(order.spreadsheet, order.sheet)
            snapshot = self._source_projection.snapshot(source)
            if snapshot is None or not timedelta(0) <= now-snapshot[1] <= timedelta(minutes=15):
                return "CURRENT_REVIEW_PENDING"
            lines = [line for line in self._tp.brief.cached_lines(order.spreadsheet)
                     if line.get("sheet") == order.sheet and line.get("sheet_row").isdecimal()
                     and int(line.get("sheet_row")) == order.row]
            if len(lines) != 1:
                return "CURRENT_REVIEW_PENDING" if not lines else "TP_SOURCE_AMBIGUOUS"
            return None if bind_tp_order(lines[0], order.spreadsheet, snapshot[0]) == order else "TP_SOURCE_CHANGED"
        proof = json.loads(command.review) if command.review else {}
        module = proof.get("business_module", proof.get("module", "quotation"))
        if proof.get("quote_popup_timeout") is True:
            if (proof.get("category") != "unknown_write" or proof.get("module") != "quotation"
                    or proof.get("reason_code") != "UPDATE_RESULT_UNCONFIRMED"
                    or {r.address.strip().casefold() for r in command.recipients} != {"linan229@qq.com"}
                    or not self._v12_store.quotation_event_active(command.inquiry_id, proof.get("original_event"), "UPDATE_RESULT_UNCONFIRMED")
                    or not self._v12_store.unknown_write_active(command.inquiry_id, proof.get("original_event"))):
                return "EVENT_RECOVERED"
            return None
        if proof.get("category") == "resource_stop":
            # A program-level resource outage: no order has to be involved, so the
            # only evidence that matters is "still the same outage, and by now it
            # has lasted long enough".
            if (proof.get("module") not in {"Browser/CDP", "INSO"}
                    or command.inquiry_id is not None
                    or proof.get("reason_code") != "PROGRAM_OPERATION_BLOCKED"
                    or {r.address.strip().casefold() for r in command.recipients} != {"linan229@qq.com"}):
                return "RESOURCE_EVENT_UNVERIFIED"
            if proof.get("procurement_query") is True:
                # The durable incident and its original clock survive a restart,
                # while the in-memory site map does not. Only the query's own
                # successful run may clear this flag.
                if self._inquiry_query_blocked_at is None:
                    return "EVENT_NOT_CURRENT"
            elif proof["module"] not in self._site_outages:
                return "EVENT_NOT_CURRENT"
            since = proof.get("blocked_since")
            try:
                since_at = datetime.fromisoformat(since) if isinstance(since, str) else None
            except ValueError:
                since_at = None
            if since_at is None or since_at.tzinfo is None or since_at > now:
                return "RESOURCE_EVENT_UNVERIFIED"
            if now - since_at < _BROWSER_BLOCK_NOTICE_AFTER:
                return "CURRENT_REVIEW_PENDING"
            return None
        if proof.get("category") == "persistent_stop":
            item = self._store.get_by_inquiry_id(command.inquiry_id)
            from src.workflow.automatic_admission import age_reason, binding_key
            if (proof.get("source_binding") != binding_key(item.record_identity)
                    or item.status.value not in {"QUEUED", "RETRY_WAIT", "RESEARCHING"}
                    or proof["module"] not in self._site_outages
                    or age_reason(proof.get("inquiry_day"), now, module="inquiry")):
                return "EVENT_NOT_CURRENT"
            current = self._current_mail_source(command.inquiry_id, now, module="inquiry")
            if current is None:
                return "CURRENT_REVIEW_PENDING"
            from src.sheets.worksheet_schema import worksheet_schema
            if current[1].cells.get(worksheet_schema(item.record_identity.worksheet.worksheet).status_column) != "未发":
                return "EVENT_NOT_CURRENT"
            return None
        if proof.get("reason_code") == "AI_RECOGNITION_MISMATCH":
            failure = self._pre_submit_failure_event(command.inquiry_id, now, manual=proof.get("manual") is True)
            if (failure is None or failure.event_id != proof.get("original_event")
                    or {r.address.strip().casefold() for r in command.recipients} != {"linan229@qq.com"}):
                return "EVENT_RECOVERED"
        if proof.get("reason_code") == "NO_MATCHING_PRODUCT":
            from src.workflow.automatic_admission import age_reason
            if not proof.get("manual") and age_reason(proof.get("inquiry_day"), now, module="inquiry"):
                return "ORDER_AGE_EXCLUDED"
            failure = self._no_quote_event(command.inquiry_id, now, manual=proof.get("manual") is True)
            if failure is None or failure.event_id != proof.get("original_event"):
                return "EVENT_RECOVERED"
            recipients = (NotificationRecipient("owner", "linan229@qq.com"),
                          NotificationRecipient("ops", "shawn@inso-hk.com"))
            # Claimed commands contain only due recipients, not already SENT peers.
            if (any(r not in recipients for r in command.recipients)
                    or command.command_id != f"purchase-exception:{command.inquiry_id}:RESEARCH:NO_MATCHING_PRODUCT:recipients-v2"
                    or not self._v12_store.notification_already_created(
                        command.command_id, command.inquiry_id, command.kind, recipients)):
                return "RECIPIENT_NOT_CONFIGURED"
        current = self._current_mail_source(command.inquiry_id, now, module=module, manual=proof.get("manual") is True)
        if current is None:
            return "CURRENT_REVIEW_PENDING"
        if proof.get("reason_code") == "NO_MATCHING_PRODUCT":
            from src.sheets.worksheet_schema import worksheet_schema
            from src.workflow.automatic_admission import binding_key
            if (proof.get("source_binding") != binding_key(current[0].record_identity)
                    or current[1].cells.get(worksheet_schema(current[0].record_identity.worksheet.worksheet).status_column) != "未发"):
                return "EVENT_RECOVERED"
        if proof.get("reason_code") == "AI_RECOGNITION_MISMATCH":
            from src.sheets.worksheet_schema import worksheet_schema
            from src.workflow.automatic_admission import binding_key
            if (proof.get("source_binding") != binding_key(current[0].record_identity)
                    or current[1].cells.get(worksheet_schema(current[0].record_identity.worksheet.worksheet).status_column) != "未发"):
                return "EVENT_RECOVERED"
        if command.kind in {NotificationKind.IMPORTANT_ORDER, NotificationKind.DUPLICATE_ORDER}:
            if command.kind is NotificationKind.IMPORTANT_ORDER and proof.get("business_decision") is not None:
                from src.workflow.v12_notifications import verified_business_snapshot
                if verified_business_snapshot(command, current[0], current[1]) is None:
                    return "BUSINESS_TRIGGER_CHANGED"
            from src.sheets.worksheet_schema import worksheet_schema
            status = current[1].cells.get(worksheet_schema(current[0].record_identity.worksheet.worksheet).status_column)
            if status not in {"未发", "发给采购", "采购已报价"}:
                return "EVENT_NOT_CURRENT"
        if command.kind is NotificationKind.PURCHASE_EXCEPTION:
            if proof.get("reason_code") in {"PURCHASE_FOLLOW_UP_REQUIRED", "SOURCE_STATUS_NOT_UPDATED"}:
                from src.sheets.worksheet_schema import worksheet_schema
                if current[1].cells.get(worksheet_schema(current[0].record_identity.worksheet.worksheet).status_column) != "发给采购":
                    return "EVENT_RECOVERED"
            if proof.get("reason_code") == "PURCHASE_FOLLOW_UP_REQUIRED":
                from src.workflow.purchase_follow_up import purchase_episode_overdue
                from src.workflow.v13_follow_up_store import V13PurchaseFollowUpStore
                episode = V13PurchaseFollowUpStore(self._v12_store.database_path).latest(command.inquiry_id)
                if episode is None or episode.episode_id != proof.get("original_event") or not purchase_episode_overdue(episode, now):
                    return "EVENT_RECOVERED"
            if proof.get("reason_code") == "SOURCE_STATUS_NOT_UPDATED" and not self._v12_store.quotation_event_active(
                    command.inquiry_id, proof["original_event"], "SOURCE_STATUS_NOT_UPDATED"):
                return "EVENT_RECOVERED"
            if proof.get("category") == "unknown_write":
                if not self._v12_store.unknown_write_active(command.inquiry_id, proof["original_event"]):
                    return "EVENT_RECOVERED"
            elif proof.get("category") == "manual_login" and "INSO" not in self._site_manual_wait:
                return "EVENT_RECOVERED"
        return None

    def _catalog_source(self, worksheet, rows, items, *, observed_at=None, catalog=None, brief_lines=None):
        from datetime import datetime, time

        from src.research.detailed import DetailedOrder
        from src.sheets.pending import identify_worksheet_row, usable_brand
        from src.sheets.tp_brief import quantity_value
        from src.sheets.worksheet_schema import worksheet_schema
        from src.workflow.automatic_admission import SHANGHAI, inquiry_day, source_date
        from src.workflow.v13_quotation import expected_source_brand
        schema = worksheet_schema(worksheet.worksheet)
        brief = getattr(self, "_mail_brief", None)
        lines = brief_lines if brief_lines is not None else brief.cached_lines(worksheet.spreadsheet) if brief else ()
        from collections import defaultdict
        by_location, by_row = defaultdict(list), defaultdict(list)
        for item in items:
            if item.record_identity.worksheet == worksheet:
                by_location[(item.record_identity.row_position, item.mpn, item.quantity, expected_source_brand(item))].append(item)
        for line in lines:
            pointer = line.get("sheet_row")
            if line.get("sheet") == worksheet.worksheet and isinstance(pointer, str) and pointer.isdecimal():
                by_row[int(pointer)].append(line)
        entries = []
        for row in rows:
            try:
                identity = identify_worksheet_row(worksheet, row)
                matched = by_location.get((row.row_position, row.cells.get(schema.model_column), row.cells.get(schema.quantity_column), row.cells.get(schema.brand_column)), ())
                bound_identity = matched[0].record_identity if len(matched) == 1 else identity
                day, date_origin = source_date(bound_identity, row, by_row.get(row.row_position, ()), lambda matched=matched: matched[0].created_at if len(matched) == 1 else None,
                    recorded_source_date=getattr(matched[0], "source_order_date", None) if len(matched)==1 else None,
                    as_of=observed_at or utc_now(), conservative_intake=False)
                # Market-report association only: a blank optional brief date is
                # missing evidence, not a contradiction of an exact original intake.
                if (day is None and date_origin == "RFQ_DATE" and len(matched) == 1
                        and len(by_row.get(row.row_position, ())) == 1
                        and not str(by_row[row.row_position][0].get("rfq_date") or "").strip()):
                    day = getattr(matched[0], "source_order_date", None) or matched[0].created_at
                    date_origin = "SOURCE_ORDER_DATE" if getattr(matched[0], "source_order_date", None) else "LOCAL_INTAKE_APPROXIMATION"
                parsed = inquiry_day(day)
                if parsed is None:
                    stamp = None
                else:
                    try:
                        stamp = datetime.fromisoformat(str(day))
                        if stamp.tzinfo is None:
                            stamp = stamp.replace(tzinfo=SHANGHAI)
                    except ValueError:
                        stamp = datetime.combine(parsed, time(), SHANGHAI)
                try:
                    quantity = quantity_value(row.cells[schema.quantity_column])
                    if quantity <= 0:
                        raise ValueError("QUANTITY_UNVERIFIED")
                except (ValueError, TypeError, KeyError):
                    if row.cells.get(schema.model_column):
                        entries.append((str(identity), DetailedOrder(row.cells[schema.model_column]), None))
                    continue
                if not row.cells.get(schema.model_column):
                    continue
                customer = schema.fixed_customer_name or row.cells.get(schema.customer_name_column)
                order = DetailedOrder(row.cells[schema.model_column], usable_brand(row.cells.get(schema.brand_column)),
                    quantity, customer, str(day) if day else None, worksheet.worksheet, row.row_position, spreadsheet=worksheet.spreadsheet,
                    date_source=("本地订单日期（近似）" if date_origin == "LOCAL_INTAKE_APPROXIMATION" else
                                     "原表日期（非客户发信时间）" if date_origin == "SOURCE_ORDER_DATE" else None))
                entries.append((str(identity), order, stamp))
            except (TypeError, ValueError, KeyError):
                # A malformed competing row must not make an older same-model
                # record appear uniquely latest.
                if row.cells.get(schema.model_column):
                    entries.append((str((worksheet, row.row_position)),
                        DetailedOrder(row.cells[schema.model_column]), None))
                continue
        (catalog or self._research_catalog).observe(worksheet, entries, observed_at=observed_at)

    def _observe_catalog_rows(self, worksheet, rows, started_at):
        try:
            items = self._store.all_items() if self._store else ()
            self._catalog_source(worksheet, rows, items, observed_at=started_at)
        except Exception:  # noqa: BLE001 - optional enrichment cannot affect business safety
            self._research_catalog.invalidate(worksheet, observed_at=started_at)
            log.warning("Detailed research order catalog unavailable")

    def _observe_source_rows(self, worksheet, rows, failed, *, ticket=None, observed_at=None, cached=False):
        if ticket is None:
            ticket = self._source_projection.begin_update(worksheet)
        completed = False
        try:
            items = self._store.all_items() if self._store else ()
            accepted = self._source_projection.observe(worksheet, rows, items, at=observed_at or utc_now(), failed=failed, ticket=ticket)
            if not accepted:
                completed = True
                return False
            if failed or not cached:
                self._research_catalog.invalidate(worksheet, observed_at=observed_at)
            if self._v12_store is not None:
                self._quotation_unknown_ids = self._v12_store.quotation_unknown_ids()
            for item in items:
                if item.record_identity.worksheet == worksheet:
                    self._invalidate_order_view(item.inquiry_id)
            self._view_last_refresh = 0
            completed = True
            return True
        except Exception:  # noqa: BLE001 - observation never controls business execution
            self._research_catalog.invalidate(worksheet, observed_at=observed_at)
            log.warning("Source observation unavailable; display remains unverified")
            return False
        finally:
            self._source_projection.end_update(worksheet, failed=not completed, ticket=ticket)

    def get_v12_order_state(self, inquiry_id):
        dto = self._v13_states.get(inquiry_id)
        if dto is not None and self._v12_store is not None:
            # A closed order must not keep a quotation observation alive: the Owner
            # finished that line in the sheet, so "quote failed / status not synced"
            # would colour a finished order for the rest of the session. A purchased
            # order keeps a genuine quotation failure visible, but not a "write the
            # status back" reminder — the sheet is the authority for that.
            try:
                state = self._v12_store.business_state(inquiry_id)
                if (state is BusinessState.HUMAN_COMPLETED
                        or (state is BusinessState.PURCHASE_RECORDED
                            and dto.business_label is V12BusinessLabel.QUOTATION_STATUS_PENDING)):
                    dto = None
            except KeyError:
                pass
        if dto is None:
            if self._v12_store is None:
                preview = self._startup_interruptions.get(inquiry_id)
                dto = preview[0] if preview else None
            else:
                try:
                    dto = read_v12_order_state(self._v12_store, inquiry_id)
                except KeyError:
                    return None
        # Quotation observation may not erase durable alerts or unknown writes.
        if dto is not None and self._v12_store is not None:
            try:
                durable = read_v12_order_state(self._v12_store, inquiry_id)
                dto = replace(dto, active_alerts=durable.active_alerts,
                              latest_active_alert=durable.latest_active_alert,
                              event_history=durable.event_history,
                              waiting_label=(dto.waiting_label or dto.business_label.value)
                              + ("；原写入待核对，不会自动重做" if durable.business_label.value in {
                                  "处理中断（可能已发送，请先核对）", "已发采购（待确认）", "采购已处理，表格状态待人工更新"} else ""))
            except KeyError:
                pass
        if dto is not None and inquiry_id in self._quotation_unknown_ids:
            dto = replace(dto, waiting_label=(dto.waiting_label or dto.business_label.value)
                          + "；原报价写入待人工核对，不会自动重做")
        return self._source_projection.project(dto, now=utc_now()) if dto is not None else None

    def _idle_login_tick(self, *, now):
        """Optional maintenance at the serial poll boundary; never a business fault."""
        if not self._v13_enabled:
            return
        # RFQ-021-R4: idle keep-alive opens Chrome pages for no particular order.
        # A scoped trial or a preview has no standing to do that.
        if getattr(self, "_preview_mode", False) or getattr(self, "_enforce_scope", False):
            return
        paused = self._combined is not None and self._combined.v12_paused
        if self._state is not RunState.RUNNING or paused or self._immediate_stop_requested():
            self._idle_empty_polls = 0
            self._idle_login_since = now
            return
        if self._v12_composition.coordinator.pending_rows_seen:
            self._idle_empty_polls = 0
            self._idle_login_since = now
            return
        browser = getattr(self._browser_handle, "browser", None)
        if browser is None and self._keepalive_protected_targets:
            # Reuse the canonical sweep attach path to resolve Owner-closed targets.
            try:
                self._run_login_sweep(background=True, check_only=True)
            except Exception:  # noqa: BLE001 - optional maintenance/page check cannot block workflow
                self._append_log("WARNING", "保活人工页面状态暂不可确认，继续保留。")
            self._idle_empty_polls = 0
            self._idle_login_since = now
            return
        try:
            protected = bool(self._live_keepalive_pages(browser)) if self._keepalive_protected_targets else False
        except Exception:  # noqa: BLE001 - uncertainty retains the human boundary
            protected = True
        if protected:
            # Owner has an open repair boundary. Do not accumulate another failed sweep.
            self._idle_empty_polls = 0
            self._idle_login_since = now
            return
        self._idle_empty_polls += 1
        if self._idle_empty_polls < 2 or now - self._idle_login_since < timedelta(minutes=30):
            return
        self._idle_empty_polls = 0
        self._idle_login_since = now
        self._append_log("INFO", "连续空闲30分钟，开始后台网站登录保活。")
        try:
            results = tuple(self._run_login_sweep(background=True))
            if (not results and not self._immediate_stop_requested()) or any(
                    not isinstance(r, SiteLoginResult) or not isinstance(r.outcome, SiteLoginOutcome)
                    or not isinstance(r.site, str) for r in results):
                raise ValueError("idle login result unavailable")
        except Exception:  # noqa: BLE001 - optional maintenance cannot stop business
            results = (SiteLoginResult("登录保活", SiteLoginOutcome.UNAVAILABLE),)
        for result in results:
            if result.outcome in {SiteLoginOutcome.SIGNED_IN, SiteLoginOutcome.ALREADY_SIGNED_IN}:
                continue
            self._append_log("WARNING", f"网站登录保活异常：{result.site}；{result.outcome.value}")
            try:
                recipients = (NotificationRecipient("owner", "linan229@qq.com"),)
                command_id = f"idle-login:{self._cycle_id}:{result.site}:{result.outcome.value}"
                if not self._v12_store.notification_already_created(
                        command_id, None, NotificationKind.PURCHASE_EXCEPTION, recipients):
                    self._v12_store.enqueue_notification(NotificationCommand(
                        command_id, None, NotificationKind.PURCHASE_EXCEPTION, recipients,
                        "网站登录保活异常",
                        f"网站：{result.site}\n结果：{result.outcome.value}\n请人工检查网站登录；询价轮询继续。",
                        None, now))
            except Exception:  # noqa: BLE001 - log maintenance/outbox failure without changing business state
                self._append_log("WARNING", "登录保活异常提醒未入队，请检查通知台账。")
        self._idle_login_since = utc_now()  # New idle window begins after the sweep finishes.

    def start_order_mail_check(self) -> bool:
        if not self._external_action_allowed("smtp", "订单邮件检查"):
            return False
        if not self._mail_start_retry_lock.acquire(blocking=False):
            return False
        try:
            return self._start_order_mail_check_guarded()
        finally:
            self._mail_start_retry_lock.release()

    def _start_order_mail_check_guarded(self) -> bool:
        with self._lock:
            if (self._closed or self._closing_intent.is_set()
                    or (self._order_mail_thread and self._order_mail_thread.is_alive())):
                return False
            self._order_mail_report = None
            self._order_mail_stage = "RUNNING"
            self._mail_initial_quiescence_lost = True
            self._order_mail_thread = threading.Thread(
                target=self._order_mail_worker, name="sales-header-owner-review", daemon=True,
            )
            self._order_mail_thread.start()
            return True

    def order_mail_running(self) -> bool:
        thread = self._order_mail_thread
        return bool(thread and thread.is_alive())

    def get_order_mail_report(self) -> str | None:
        return self._order_mail_report

    def get_order_mail_stage(self):
        return self._order_mail_stage

    def _notify_order_exception(self, **kwargs):
        from src.workflow.order_notifications import OrderExceptionNotifications
        if self._order_notifications is None:
            self._order_notifications = OrderExceptionNotifications(self.root)
        self._order_notifications.notify(**kwargs)

    def _resolve_order_exception(self, pi_no, *, at):
        if self._order_notifications is not None:
            self._order_notifications.resolve_order(pi_no, at=at)

    @foreground_resources
    def _order_mail_worker(self) -> None:
        from .sales_header import run_sales_header_check
        try:
            if self._order_notifications is None and (self.root / ".tmp/v14-notifications/outbox.sqlite3").exists():
                from src.workflow.order_notifications import OrderExceptionNotifications
                self._order_notifications = OrderExceptionNotifications(self.root)
            stage, text = run_sales_header_check(
                config_path=self.config_path,
                production_path=self.production_path, root=self.root, notify=self._notify_order_exception,
                resolve_notify=self._resolve_order_exception,
                page_admission=self._page_admission,
            )
        except Exception:  # noqa: BLE001 - never leak provider/customer data
            stage, text = "STOPPED", "订单头部检查未完成；未保存或提交，请检查配置后重试。"
        with self._lock:
            self._order_mail_stage = stage
            self._order_mail_report = text

    def start_login_all_sites(self) -> None:
        # RFQ-021-R3 P0-C: the sweep drives every site's login with no order
        # filter. A Google write permission says nothing about that, so an
        # enforced scope refuses it outright rather than checking a target.
        if self._preview_mode or self._enforce_scope:
            self._append_log("WARNING", "一键登录在预览或受控试运行模式下不可用。")
            return
        if not self._mail_start_retry_lock.acquire(blocking=False):
            self._append_log("WARNING", "独立服务正在初始化，请稍后再执行登录检查。")
            return
        try:
            self._start_login_all_sites_guarded()
        finally:
            self._mail_start_retry_lock.release()

    def _start_login_all_sites_guarded(self) -> None:
        """Walk every site once, in one background thread, and report back.

        Non-blocking on purpose: the dashboard button must stay responsive
        while a sweep takes minutes. A sweep and a run are never allowed to
        overlap -- both drive the same Chrome, and the sweep is meant to be the
        thing that happens *before* 开始询价.
        """

        with self._lock:
            if self._closed or self._closing_intent.is_set():
                return
            if self._login_all_thread is not None and self._login_all_thread.is_alive():
                return
            if self._state in (RunState.RUNNING, RunState.QUOTATION_RUNNING, RunState.STOPPING_AFTER_CYCLE):
                self._append_log(
                    "WARNING", "正在询价，请先等待本轮结束再执行一键登录"
                )
                return
            self._mail_initial_quiescence_lost = True
            self._login_all_thread = threading.Thread(
                target=self._login_all_worker,
                name="production-login-all-sites",
                daemon=True,
            )
            thread = self._login_all_thread
        self._append_log("INFO", "开始依次登录所有网站…")
        thread.start()

    def login_all_running(self) -> bool:
        thread = self._login_all_thread
        return thread is not None and thread.is_alive()

    def get_login_all_report(self) -> SiteLoginReport | None:
        return self._login_all_report

    def on_login_all(self, callback) -> None:
        with self._lock:
            if callback is None:
                self._login_all_callbacks.clear()
            elif callback not in self._login_all_callbacks:
                self._login_all_callbacks.append(callback)

    def _login_all_worker(self) -> None:
        started_at = utc_now()
        try:
            results = self._run_login_sweep()
        except Exception as exc:  # noqa: BLE001 - always return a visible verdict
            log_step("login-sweep-worker", cause=exc)
            results = (SiteLoginResult("登录检查", SiteLoginOutcome.UNAVAILABLE,
                                       "登录检查未完成，请在 Chrome 检查后重试"),)
        self._idle_empty_polls = 0
        self._idle_login_since = utc_now()
        report = SiteLoginReport(tuple(results), started_at, utc_now())
        with self._lock:
            self._login_all_report = report
            callbacks = tuple(self._login_all_callbacks)
        for callback in callbacks:
            try:
                callback(report)
            except Exception as exc:  # noqa: BLE001 - fail closed at runtime boundary
                log.debug("login sweep callback failed (%s)", type(exc).__name__)

    @foreground_resources
    def _run_login_sweep(self, *, background=False, check_only=False, only_sites=None) -> tuple[SiteLoginResult, ...]:
        """Attach the approved CDP browser, sweep it, then give it back."""

        # RFQ-021-R4/R5: a login sweep is a whole-browser effect with no order
        # filter, so it cannot belong to a scoped trial or a preview. The button
        # already refused it; these two automatic paths (`business_continuations`,
        # `_idle_login_tick`) are the same refusal, and `check_only` is included
        # because it still attaches the protected browser and parks a target.
        if getattr(self, "_preview_mode", False) or getattr(self, "_enforce_scope", False):
            self._append_log("WARNING", "预览或受控试运行不执行跨站点登录巡检。")
            return ()

        try:
            production_config = json.loads(
                self.production_path.read_text(encoding="utf-8")
            )
            research_config = load_runtime_config(self.config_path)
        except Exception as exc:  # noqa: BLE001 - fail closed at runtime boundary
            log_step("login-sweep-config", cause=exc)
            return (
                SiteLoginResult(
                    "本地配置",
                    SiteLoginOutcome.UNAVAILABLE,
                    "本地运行配置不可用，无法开始登录",
                ),
            )
        probe = self.cdp_probe or probe_loopback_endpoint
        try:
            borrowed = background and self._browser_handle is not None
            handle = self._browser_handle if borrowed else self._browser_acquirer(
                research_config.cdp.cdp_url,
                self.root,
                production_config,
                probe=probe,
            )
        except Exception as exc:  # noqa: BLE001 - fail closed at runtime boundary
            log_step("login-sweep-cdp", cause=exc)
            return (
                SiteLoginResult(
                    "浏览器（CDP）",
                    SiteLoginOutcome.UNAVAILABLE,
                    ("Chrome 已启动，但会话初始化超时；标签页可能无响应。"
                     "请先保留未保存内容，恢复或关闭无响应标签页后重试"
                     if getattr(exc, "reason_code", None) == "CDP_SESSION_INITIALIZATION_TIMEOUT"
                     else "无法连接或启动已授权的 Chrome，请先打开该浏览器"),
                ),
            )
        try:
            if check_only:
                self._park_browser(handle.browser)
                return ()
            if background and self._live_keepalive_pages(handle.browser):
                self._park_browser(handle.browser)
                return ()
            existing_pages = tuple(handle.browser.contexts[0].pages) if background else ()
            if background:
                self._protect_keepalive_pages(existing_pages)
            options = ({"present_failures": False,
                        "stop_requested": self._immediate_stop_requested,
                        "wait": self._stop.wait} if background else {})
            if only_sites is not None:
                options["only_sites"] = only_sites
            results = sweep_sites(
                handle.browser,
                bom_ai=research_config.bom_ai,
                timeout_ms=research_config.browser.timeout_ms,
                **options,
            )
            if any(r.outcome not in {
                    SiteLoginOutcome.SIGNED_IN, SiteLoginOutcome.ALREADY_SIGNED_IN} for r in results):
                self._protect_keepalive_pages(handle.browser.contexts[0].pages)
            if background and not self._immediate_stop_requested():
                context, = handle.browser.contexts
                if not any(not p.is_closed() and p.url == "about:blank" for p in context.pages):
                    new_background_page(handle.browser, context, timeout_ms=research_config.browser.timeout_ms)
                if all(r.outcome in {SiteLoginOutcome.SIGNED_IN,
                                     SiteLoginOutcome.ALREADY_SIGNED_IN} for r in results) and results and not any(
                        not p.is_closed() and p.url != "about:blank" for p in existing_pages):
                    self._park_browser(handle.browser)
                # Failed or pre-existing nonblank pages are retained for human review.
            return results
        except SiteSweepError as exc:
            log_step("login-sweep-start", cause=exc)
            return (
                SiteLoginResult(
                    "浏览器（CDP）",
                    SiteLoginOutcome.UNAVAILABLE,
                    "浏览器里没有可用的会话上下文",
                ),
            )
        finally:
            if not borrowed:
                self._release_sweep_browser(handle)

    @staticmethod
    def _release_sweep_browser(handle: BrowserHandle) -> None:
        """Detach the sweep client; never stop the protected session browser."""

        try:
            # Even a browser launched by this sweep contains the manual-login
            # pages and persistent session. Only detach our client.
            handle.disconnect()
        except Exception as exc:  # noqa: BLE001 - fail closed at runtime boundary
            log.warning("the login sweep browser could not be released (%s)", type(exc).__name__)

    def reconcile_v12_save(self, inquiry_id: str, *, at: datetime):
        """Run only the existing read-only reconciliation contract.

        Production composition must supply the verified read-only adapter; a
        missing composition is not silently replaced with an absence guess.
        """

        if self._v12_store is None:
            raise V12DatabaseError("V1.2 persistence is unavailable")
        if self._v12_composition is None:
            raise V12DatabaseError("V1.2 read-only save reconciler is unavailable")
        reconciler = self._v12_composition.save_reconciler
        return self._v12_store.reconcile_unknown_save(
            inquiry_id, reconciler, at=at
        )

    def get_health(self):
        return self._health

    def get_logs(self):
        with self._lock:
            return tuple(self._logs)

    def get_diagnostics(self):
        with self._lock:
            return DiagnosticSnapshot(
                self._run_id,
                max(0, (utc_now() - self._started).total_seconds())
                if self._started
                else 0,
                0,
                "running" if self._thread and self._thread.is_alive() else "stopped",
                self._last_poll,
            )

    def open_excel(self):
        if self._excel and self._excel.exists():
            os.startfile(self._excel)

    def open_results_dir(self):
        path = self._excel.parent if self._excel else self.root / "runtime"
        if sys.platform == "win32":
            os.startfile(path)
        else:
            subprocess.Popen(["xdg-open", str(path)])

    def on_status_change(self, callback):
        with self._lock:
            if callback is None:
                self._status_callbacks.clear()
            elif callback not in self._status_callbacks:
                self._status_callbacks.append(callback)

    def on_log(self, callback):
        with self._lock:
            if callback is None:
                self._log_callbacks.clear()
            elif callback not in self._log_callbacks:
                self._log_callbacks.append(callback)

    def request_process_service_stop(self):
        """Nonblocking exit intent; final shutdown still owns all joins."""
        with self._mail_phase_lock:
            self._closing_intent.set()
        service = self._mail_research_service
        if service is not None:
            stop = getattr(service, "stop_event", None)
            wake = getattr(service, "wake", None)
            if stop is not None:
                stop.set()
            if wake is not None:
                wake.set()

    def shutdown(self):
        self.request_process_service_stop()
        # A retry and the CLOSED transition share one lifecycle gate: no retry
        # can pass its closed check and then start after shutdown is published.
        with self._mail_start_retry_lock, self._lock:
            if self._closed:
                return
            self._closed = True
            with self._poll_gate:
                self._stop.set()
            service = self._mail_research_service
            if service is not None:
                stop = getattr(service, "stop_event", None)
                wake = getattr(service, "wake", None)
                if stop is not None:
                    stop.set()
                if wake is not None:
                    wake.set()
            thread = self._thread
            login_thread = self._login_all_thread
            mail_thread = self._order_mail_thread
        if thread and thread is not threading.current_thread():
            thread.join()
        if login_thread and login_thread is not threading.current_thread():
            login_thread.join()
        if mail_thread and mail_thread is not threading.current_thread():
            mail_thread.join()
        # Serialize shutdown with a retry that has already passed its closed check.
        with self._mail_start_retry_lock:
            if self._mail_research_service is not None:
                self._mail_research_service.close()
        retry_thread = self._mail_start_retry_thread
        if retry_thread and retry_thread is not threading.current_thread():
            retry_thread.join()
        local_thread = self._local_view_thread
        if local_thread and local_thread is not threading.current_thread():
            local_thread.join()
        if self._order_notifications is not None:
            self._order_notifications.close()
        with self._lock:
            self._status_callbacks.clear()
            self._log_callbacks.clear()
            self._login_all_callbacks.clear()

    def _notify(self):
        status = self.get_status()
        self._cache_workbench(session=status)
        for cb in tuple(self._status_callbacks):
            cb(status)

    def _observe_stage(self, module, stage, *, site=None, order_ref=None):
        observer = getattr(self, "_observation", None)
        if observer is not None:
            observer.stage(module, stage, site=site, order_ref=order_ref)

    def get_workbench_snapshot(self):
        # GUI path: only locks and immutable references, never SQLite/Excel/stat.
        with self._snapshot_lock:
            snapshot = self._view_snapshot
        revision, modules, started, tick, finished, timings, durations, planned, recovery = self._observation.snapshot()
        return replace(snapshot, revision=snapshot.revision + revision,
            modules=modules, cycle_started_at=started, cycle_started_monotonic=tick,
            cycle_finished_at=finished, local_loading=self._view_loading,
            timings=timings, cycle_durations=durations,
            planned_check_at=planned, recovery_site=recovery,
            faults=self._fault_diagnostics())

    def _invalidate_order_view(self, key):
        # Existing callbacks may run alongside the existing refresh worker.
        # They mark a bounded dirty key; only the projection gate mutates cache.
        with self._snapshot_lock:
            if key in self._view_state_cache and len(self._view_dirty) < 1000:
                self._view_dirty.add(key)

    def _cache_workbench(self, *, force=False, session=None, items=None):
        gate = getattr(self, "_view_gate", None)
        if gate is None or not gate.acquire(blocking=False):
            return
        try:
            if not force and monotonic()-self._view_last_refresh < 2:
                if session is not None:
                    with self._snapshot_lock:
                        self._view_snapshot = replace(self._view_snapshot, session=session)
                return
            self._view_last_refresh = monotonic()
            self._hydrate_fault_diagnostics()
            with self._snapshot_lock:
                dirty, self._view_dirty = self._view_dirty, set()
            for key in dirty:
                self._view_state_cache.pop(key, None)
            from src.workflow.tp_research import task_key

            from .tp_composition import tp_display_orders
            # Existing workers already load these canonical records. Read no
            # site or production state on demand from the GUI.
            if items is None:
                items = {i.inquiry_id: i for i in self._store.all_items()} if self._store else {}
            merged = {o.inquiry_id: o for o in self._results}
            merged.update({o.inquiry_id: o for o in tp_display_orders(self._tp)})
            for order in self._history:
                merged.setdefault(order.inquiry_id, order)
            # Intake precedes Research output. Show canonical queued/interrupted
            # records too; absence of prices is not absence of an order.
            for key, item in items.items():
                if key in merged or not isinstance(getattr(item, "mpn", None), str):
                    continue
                brand = getattr(item, "resolved_brand", None) or getattr(item, "brand", None)
                merged[key] = Order(key, item.mpn, brand if isinstance(brand, str) else None,
                    _integer(getattr(item, "quantity", None), 0), "待验证", None, None,
                    OrderStatus.PENDING, remark="等待处理；尚无调研结果", run_id=self._run_id or "")
            # Reuse the already-loaded immutable intake field: no per-row SQL.
            for key, order in tuple(merged.items()):
                received = (getattr(items.get(key), "created_at", None)
                            or self._view_intake_times.get(key))
                if received is not None:
                    merged[key] = replace(order, received_at=received)
            orders, states = [], []
            projection_now = utc_now()
            for order in newest_orders(merged.values())[:1000]:
                key = order.inquiry_id
                if key in self._source_overrides:
                    order = replace(order, **self._source_overrides[key])
                item = items.get(key)
                identity = getattr(item, "record_identity", None)
                if identity is not None:
                    order = replace(order, source_sheet=identity.worksheet.worksheet,
                                    source_row=identity.row_position)
                    tp_key = task_key(identity.worksheet.spreadsheet,
                                      identity.worksheet.worksheet, identity.row_position)
                    target = merged.get(tp_key)
                    order = replace(order, tp_task_id=tp_key if target is not None
                        and target.module_id == "tp" and target.model == order.model
                        and target.quantity == order.quantity else None)
                cached = self._view_state_cache.get(key)
                # The cached observation is only valid while the durable state is
                # unchanged: an order that the Owner (or the reconciliation) closes
                # would otherwise keep showing its old "needs review" label and
                # colour for the rest of the session, because the local order row
                # itself never changes.
                try:
                    durable_state = (self._v12_store.business_state(key)
                                     if self._v12_store is not None else None)
                except (KeyError, V12DatabaseError, sqlite3.Error):
                    durable_state = None
                signature = (order, durable_state)
                if cached is None or cached[0] != signature or force:
                    dto = self.get_v12_order_state(key) if not key.startswith("tp_") else None
                    self._view_state_cache[key] = (signature, dto)
                dto = self._view_state_cache[key][1]
                if dto is not None:
                    # Re-evaluate freshness and in-progress source reads even
                    # when local order/ledger data remain cached.
                    dto = self._source_projection.project(dto, now=projection_now)
                    # Bound timeline/control count; absence is never success.
                    dto = replace(dto, event_history=dto.event_history[-30:])
                    states.append(dto)
                    unsettled = bool(dto.active_alerts) or dto.business_label in {
                        V12BusinessLabel.SUBMIT_UNCONFIRMED,
                        V12BusinessLabel.INTERRUPTED_POSSIBLY_SENT,
                        V12BusinessLabel.INTERRUPTED_UNSENT,
                        V12BusinessLabel.STATUS_WRITE_PENDING,
                        V12BusinessLabel.SOURCE_CHANGED,
                        V12BusinessLabel.QUOTATION_STATUS_PENDING,
                    }
                    unknown_notification = any(a.reason_code is V12ReasonCode.NOTIFICATION_UNKNOWN
                                               for a in dto.active_alerts)
                    order = replace(order, business_status=dto.waiting_label or dto.business_label.value,
                        status=OrderStatus.ERROR if unsettled else order.status,
                        delivery_status="UNKNOWN" if unknown_notification else order.delivery_status)
                if key in self._v13_states and order.module_id != "tp":
                    order = replace(order, modules=("quotation",) if order.module_id == "quotation"
                                    else ("inquiry", "quotation"))
                orders.append(order)
            self._view_state_cache = {o.inquiry_id:self._view_state_cache[o.inquiry_id] for o in orders}
            projected_session = session or self.get_status()
            with self._snapshot_lock:
                self._view_snapshot = WorkbenchSnapshot(self._view_snapshot.revision+1,
                    projected_session, self._health, tuple(orders),
                    order_states=tuple(states), logs=tuple(self._logs[-300:]), total_orders=len(merged))
        except Exception:  # noqa: BLE001 - observation can never stop a business workflow
            log.debug("Local dashboard projection unavailable")
        finally:
            gate.release()

    def _append_log(self, level, message):
        entry = LogEntry(utc_now(), level, message)
        with self._lock:
            self._logs = (self._logs + [entry])[-1000:]
            callbacks = tuple(self._log_callbacks)
        for cb in callbacks:
            cb(entry)

    def _set_health(self, statuses, overall):
        self._health = HealthReport(
            tuple(
                HealthItem(n, s)
                for n, s in zip(self._components(), statuses, strict=True)
            ),
            overall,
        )


def _integer(value, fallback):
    try:
        return int(value)
    except (ValueError, TypeError):
        return fallback if isinstance(fallback, int) else 0


def _decimal(value):
    if value is None:
        return None
    text = str(value).strip().splitlines()[0].replace("¥", "").replace(",", "")
    try:
        return Decimal(text) if text else None
    except InvalidOperation:
        return None


def _open_v12_store_if_migrated(database_path):
    try:
        with sqlite3.connect(database_path) as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        return V12Store(database_path) if version == V12_SCHEMA_VERSION else None
    except (OSError, sqlite3.Error, ValueError, V12DatabaseError):
        return None
