"""RFQ-004 operation adapter; no GUI, scheduler, mail or release integration."""
import logging
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar

from src.inso.quotation_read import INSO_LOGIN_VIOLATION_CODES
from src.inso.session import SecurityViolation
from src.research.cdp_pages import (
    PageTargetCleanupError,
    PageTargetOwnershipError,
    mark_owned_page,
    page_owner,
)
from src.workflow.v12_faults import FaultScope, V12Fault

from .inso_session import (
    InsoAuthenticationError,
    attach_inso_research_session,
    authenticated_inso_shell_available,
)

_log = logging.getLogger(__name__)
_POLL_OPERATIONS = ContextVar("poll_quotation_operations", default=None)


@contextmanager
def quotation_operation_scope():
    operations = []
    token = _POLL_OPERATIONS.set(operations)
    try:
        yield
    finally:
        _POLL_OPERATIONS.reset(token)
        with ExitStack() as closing:
            for operation in operations:
                operation._retain = False
                closing.callback(operation.close)


def settle_quotation_operations():
    """Confirm/release only this original Owner's closed quotation operations."""
    operations = _POLL_OPERATIONS.get()
    if operations is None:
        return False
    for operation in operations:
        if operation._protected or operation._session is not None and not operation._released:
            return False
        if operation._session is not None:
            page = operation._session.operation_access().operation_page().page
            if page_owner(page) != "quotation-operation":
                operation.preserve()
                raise PageTargetOwnershipError((ValueError("QUOTATION_OWNER_UNCONFIRMED"),))
            if not authenticated_inso_shell_available(operation._handle.browser):
                operation.preserve()  # Observation only; no login or credential action.
                return False
        operation.reset()  # Existing exact-owned-tab cleanup, never a guessed page.
        if operation._session is not None:
            raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_OPERATION_NOT_CLOSED")
    # Retire verified closed controllers too: TP recovery may replace the
    # client handle, and the next quotation must not borrow a stale controller.
    operations.clear()
    return True


def quotation_operations(*, browser_handle, login):
    """Share one quotation controller across the polling scope."""
    pool = _POLL_OPERATIONS.get()
    available = [operation for operation in pool or [] if not operation._protected]
    if available:
        operation = available[-1]
        if operation._handle is not browser_handle:
            raise V12Fault(FaultScope.GLOBAL_STOP, "CDP_SESSION_UNAVAILABLE")
        return operation
    operation = V13QuotationOperations(browser_handle=browser_handle, login=login)
    if pool is not None:
        operation._retain = True
        pool.append(operation)
    return operation


class V13QuotationOperations:
    """Use the caller's existing fixed CDP handle and Core-login capability.

    No browser acquisition, configuration or credential implementation is added.
    Caller owns the shared client; normal cleanup closes only this owned tab.
    RFQ-006 will compose this adapter into the existing production runtime.
    """
    def __init__(self, *, browser_handle, login, attach=attach_inso_research_session):
        if browser_handle.owned:
            raise ValueError("V1.3 requires the existing protected shared CDP handle")
        self._handle, self._login, self._attach = browser_handle, login, attach
        self._session = None
        self._protected = False
        # Why the tab was preserved decides what the next stage reports: a real
        # login verdict and an unverifiable tab are different problems and must
        # not share the "go and verify the login" wording.
        self._protected_reason = "INSO_AUTHENTICATION_REQUIRED"
        self._retain = False
        self._released = False

    def open(self, inquiry_id):
        if self._protected:
            raise V12Fault(FaultScope.GLOBAL_STOP, self._protected_reason)
        if self._session is not None:
            if not self._retain or not self._released:
                raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_OPERATION_NOT_CLOSED")
            try:
                page = self._session.operation_access().operation_page().page
            except SecurityViolation:
                # Do not close or navigate a page whose identity is uncertain.
                self._session = None
            else:
                if page_owner(page) != "quotation-operation":
                    self.preserve("INSO_OPERATION_NOT_CLOSED")
                    raise PageTargetOwnershipError((ValueError("QUOTATION_OWNER_UNCONFIRMED"),))
                # Navigating a used ERP tab back to login can trigger its
                # iframe's beforeunload prompt. Return the finished read tab
                # and let the normal fresh path prove authentication again.
                try:
                    self.reset()
                except (SecurityViolation, V12Fault):
                    self.preserve("INSO_OPERATION_NOT_CLOSED")
                    raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_OPERATION_NOT_CLOSED") from None
        try:
            self._session = self._attach(
                "http://127.0.0.1:9222", self._handle,
                cycle_id=inquiry_id, cycle_is_drained=lambda _: False,
                login=self._login, fresh_page=True,
            )
            if not self._session.owns_operation_page:
                self.preserve()
                raise V12Fault(FaultScope.GLOBAL_STOP, "FRESH_OPERATION_REQUIRED")
            self._released = False
            if self._retain:
                mark_owned_page(self._session.operation_access().operation_page().page, "quotation-operation")
            return self._session.operation_access()
        except InsoAuthenticationError as exc:
            failure = exc
        except (PageTargetCleanupError, V12Fault):
            raise
        except Exception:  # noqa: BLE001 - shared acquisition failure, never no quotation
            raise V12Fault(FaultScope.GLOBAL_STOP, "CDP_SESSION_UNAVAILABLE") from None
        self._session_failure(failure, preserve=True)

    def _session_failure(self, exc, *, preserve):
        """Distinguish confirmed login and ownership stops from an unverified login."""
        code = exc.reason_code
        if code in {"", "AUTHENTICATION_REQUIRED"}:
            _log.warning("Unverified INSO quote login state", extra={
                "runtime_reason": "INSO_LOGIN_UNVERIFIED",
                "runtime_cause": type(exc).__name__,
                "runtime_stage": "quotation-entry",
            })
            self._session = None
            raise InsoAuthenticationError("INSO_LOGIN_UNVERIFIED") from None
        if code == "SESSION_IDENTITY_UNVERIFIED":
            if preserve:
                self.preserve("INSO_OPERATION_NOT_CLOSED")
            raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_OPERATION_NOT_CLOSED") from None
        if code not in INSO_LOGIN_VIOLATION_CODES:
            self._session = None
            raise exc
        _log.warning("Confirmed INSO quote login blocker", extra={
            "runtime_reason": "INSO_AUTHENTICATION_REQUIRED",
            "runtime_cause": type(exc).__name__,
            "runtime_trigger": code,
            "runtime_stage": "quotation-entry",
        })
        if preserve:
            self.preserve()
        raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_AUTHENTICATION_REQUIRED") from None

    def preserve(self, reason: str = "INSO_AUTHENTICATION_REQUIRED"):
        self._protected = True
        self._protected_reason = reason

    def reset(self):
        # Failed reads still close BEFORE the existing 120-second retry wait.
        retain, self._retain = self._retain, False
        try:
            self.close()
        finally:
            self._retain = retain

    def close(self):
        if self._protected:
            return
        if self._session is not None:
            session = self._session
            try:
                page = session.operation_access().operation_page().page
            except SecurityViolation:
                # An unverifiable tab is preserved, never closed, and the reason
                # is its identity -- not a login challenge it cannot prove.
                self.preserve("INSO_OPERATION_NOT_CLOSED")
                raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_OPERATION_NOT_CLOSED") from None
            if self._retain:
                self._released = True
                return
            session.close_owned_operation_tab()
            if not page.is_closed():
                raise V12Fault(FaultScope.GLOBAL_STOP, "INSO_OPERATION_NOT_CLOSED")
            self._session = None
