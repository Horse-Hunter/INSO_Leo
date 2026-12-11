"""Create CDP tabs without raising the Owner's Chrome window."""

from __future__ import annotations

import logging
import re
import sys
import threading
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Self
from urllib.parse import urlsplit
from uuid import uuid4

from src.core.cdp_artifacts import connect_with_artifacts

_LOG = logging.getLogger(__name__)


_OWNER_PREFIX = "INSO_OWNER_TAB:"
NATIVE_PROTOCOL_TIMEOUT_MS = 10000

# Re-proving a page's identity is a read-only protocol query.  When the query it-
# self does not answer (deadline, torn session, closed target) nothing about the
# page has been proven, so it is retried a bounded number of times before the
# resource is declared unowned.  A *mismatched* target id is never retried.
NATIVE_OWNER_PROOF_ATTEMPTS = 3


def ownership_failure_marker(error) -> str:
    """A stable, secret-free label for the GUI and the log.

    Only a class name and one of our own ``[A-Z_]`` marker codes are read; an
    exception message can carry site text and is never copied.
    """

    name = type(error).__name__
    marker = str(error).strip()
    if marker and re.fullmatch(r"[A-Z][A-Z0-9_]{2,63}", marker):
        return f"{name}({marker})"
    return name


def _transient_ownership_proof_failure(error) -> bool:
    """Did the proof *not answer*, as opposed to answering "not yours"?"""

    name = type(error).__name__
    if isinstance(error, (TimeoutError, ConnectionError, OSError)):
        return True
    return (type(error).__module__ or "").startswith("playwright") and name in {
        "Error", "TimeoutError", "TargetClosedError", "BrowserClosedError",
        "WebSocketError", "ConnectionClosedError",
    }


def bounded_browser_call(port, operation, *args, timeout_ms=None, **kwargs):
    """Compatibility entry; Core owns the single SDK deadline implementation."""
    from src.core import bounded_browser_call as native_call
    return native_call(port, operation, *args,
        timeout_ms=NATIVE_PROTOCOL_TIMEOUT_MS if timeout_ms is None else timeout_ms, **kwargs)


class PageTargetCleanupError(RuntimeError):
    """The client cannot safely reuse its page resources after teardown failed."""

    reason = "CDP_PAGE_CLEANUP_UNCONFIRMED"

    def __init__(self, failures):
        super().__init__(self.reason)
        self.failure_classes = tuple(type(exc).__name__ for exc in failures)


class PageTargetCreationUncertain(PageTargetCleanupError):
    """Chrome may have created a target but returned no usable target ID."""

    reason = "CDP_PAGE_CREATION_UNCONFIRMED"


class PageTargetOwnershipError(PageTargetCleanupError):
    reason = "CDP_PAGE_OWNERSHIP_UNCONFIRMED"


class ReadOnlyPageClosed(RuntimeError):
    """Only the scoped read may retry; never an uncertain write or global reset."""


class DocumentWriteHeld(RuntimeError):
    """A shared Google document has an unresolved/protected write.

    This is an admission-layer fact, not a business outcome. Callers translate
    it to their existing busy/fail-closed surface; they must never treat it as
    "nothing was written" or retry the original effect.
    """

    def __init__(self, reason: str, document) -> None:
        super().__init__(str(reason))
        self.reason = str(reason)
        self.document = tuple(document)
        self.failure_classes: tuple[str, ...] = ()


class DocumentWriteBusy(RuntimeError):
    """Another owner currently holds the atomic in-flight write lease.

    Busy is not an unknown outcome; the caller may defer/retry according to its
    existing policy. It is never converted into a durable UNKNOWN hold.
    """

    def __init__(self, document) -> None:
        super().__init__("GOOGLE_DOCUMENT_WRITE_BUSY")
        self.reason = "GOOGLE_DOCUMENT_WRITE_BUSY"
        self.document = tuple(document)
        self.failure_classes: tuple[str, ...] = ()


class DocumentWriteBlocked(DocumentWriteHeld):
    """A write that the approved run scope, or the durable ledger, forbids.

    Deliberately a ``DocumentWriteHeld``: every existing caller already treats a
    hold as "do not dispatch, do not retry", which is exactly right here. The
    reason distinguishes a policy refusal from a business uncertainty.
    """

    def __init__(self, reason: str, document) -> None:
        super().__init__(reason or "EXTERNAL_WRITE_NOT_IN_SCOPE", document)


def google_document_key(url: str) -> tuple[str, str, str]:
    """Exact Google document identity shared by quote/browser/API writers."""
    if not isinstance(url, str):
        raise TypeError("GOOGLE_DOCUMENT_UNCONFIRMED")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname != "docs.google.com"
            or not parsed.path.startswith("/spreadsheets/")):
        raise ValueError("GOOGLE_DOCUMENT_UNCONFIRMED")
    return (parsed.scheme, parsed.hostname, parsed.path)


def google_document_key_for_spreadsheet(spreadsheet_id: str) -> tuple[str, str, str]:
    """Canonical key for an ID passed to the Sheets API transport."""
    if not isinstance(spreadsheet_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", spreadsheet_id):
        raise ValueError("GOOGLE_SPREADSHEET_UNCONFIRMED")
    return ("https", "docs.google.com", f"/spreadsheets/d/{spreadsheet_id}/edit")


def _intent_document_key(document) -> str:
    """Stable text key for the durable journal; never contains field values."""
    return "|".join(str(part) for part in document)


class PageResourceAdmission:
    """One injected, fail-closed admission shared by attached clients.

    Contains sanitized fault metadata only; never Playwright objects. A reconnect
    cannot clear uncertainty. Reconciliation requires a new reviewed lifecycle.
    """

    def __init__(self, *, parent=None, write_policy=None):
        self._parent = parent
        self._lock = threading.Lock()
        self._failure = None
        # Document key -> {owner token: sanitized reason}. The root admission
        # owns every hold so sibling/child services cannot bypass it.
        self._document_holds = {}
        # Document key -> {owner token: reentrant in-flight write count}.
        self._document_writers = {}
        # Root-only: approved-scope gate for every Google write (RFQ-021 B5).
        self._write_policy = write_policy
        # Root-only: durable write-intent journal (RFQ-021 B6). Optional so the
        # in-memory admission keeps working where no database exists.
        self._write_journal = None
        # Document key + owner -> intent id, so a hold can open the intent.
        self._write_intents = {}

    def attach_write_journal(self, journal):
        """Attach the durable ledger on the root admission, before any write."""
        root = self._document_root()
        with root._lock:
            root._write_journal = journal

    def _journal(self):
        root = self._document_root()
        return root._write_journal

    def _require_write_allowed(self, key):
        """Refuse before any dispatch when the approved scope forbids writes."""
        root = self._document_root()
        policy = root._write_policy
        if policy is None or policy.allows("google"):
            return
        raise DocumentWriteBlocked(policy.denial_reason("google"), key)

    def _begin_write_intent(self, key, kind):
        """Persist the intent before the caller can dispatch anything."""
        journal = self._journal()
        if journal is None:
            return None
        try:
            reason = journal.open_reason(_intent_document_key(key))
            if reason:
                raise DocumentWriteHeld(reason, key)
            return journal.begin(_intent_document_key(key), kind)
        except DocumentWriteHeld:
            raise
        except Exception:  # noqa: BLE001 - an unreadable ledger must block writes
            raise DocumentWriteHeld("WRITE_LEDGER_UNAVAILABLE", key) from None

    def _end_write_intent(self, key, intent_id, *, held_reason=None):
        """Settle or keep the intent open.

        A settlement failure is deliberately *not* raised: the row simply stays
        PENDING/UNKNOWN, which is exactly the fail-closed state a later process
        must see. Raising here would also mask whatever the caller was already
        handling when the lease ended.
        """
        journal = self._journal()
        if journal is None or intent_id is None:
            return
        try:
            if held_reason:
                journal.mark_unknown(intent_id, held_reason)
            else:
                journal.settle(intent_id)
        except Exception:  # noqa: BLE001 - an unsettled row keeps blocking writes
            return

    def invalidate(self, error):
        with self._lock:
            if self._failure is None:
                self._failure = type(error), error.reason, error.failure_classes

    @property
    def failed_locally(self):
        with self._lock:
            return self._failure is not None

    def is_open_nonblocking(self):
        """Fail closed if admission or its lock cannot be inspected immediately."""
        if self._parent is not None and not self._parent.is_open_nonblocking():
            return False
        if not self._lock.acquire(blocking=False):
            return False
        try:
            return self._failure is None
        finally:
            self._lock.release()

    def require_open(self):
        if self._parent is not None:
            self._parent.require_open()
        with self._lock:
            failure = self._failure
        if failure is not None:
            kind, reason, classes = failure
            error = kind(())
            error.reason, error.failure_classes = reason, classes
            raise error

    def _document_root(self):
        node = self
        seen = set()
        while node._parent is not None:
            if id(node) in seen:
                raise RuntimeError("PAGE_ADMISSION_CYCLE")
            seen.add(id(node))
            node = node._parent
        return node

    def hold_document(self, document, owner, reason="GOOGLE_WRITE_UNCONFIRMED", *, page=None):
        """Record one fail-closed owner on the shared root for this document.

        ``page`` is optional: when supplied, the hold is dropped once that exact
        page is provably closed. It never treats a closed page as a confirmed
        write; it only ends page-level uncertainty. Durable business holds remain
        independent.
        """
        key = tuple(document)
        root = self._document_root()
        with root._lock:
            holds = root._document_holds.setdefault(key, {})
            holds.setdefault(owner, (str(reason), page))
            # The durable intent must say UNKNOWN even if this process dies
            # between publishing the hold and releasing the lease. Pop it so a
            # later lease release cannot settle what just became uncertain.
            intent_id = root._write_intents.pop((key, owner), None)
        if intent_id is not None:
            self._end_write_intent(key, intent_id, held_reason=str(reason))

    def release_document(self, document, owner):
        """Release only this owner's hold; never clear another uncertainty."""
        key = tuple(document)
        root = self._document_root()
        with root._lock:
            holds = root._document_holds.get(key)
            if holds is None:
                return
            holds.pop(owner, None)
            if not holds:
                root._document_holds.pop(key, None)

    def begin_document_write(self, document, owner, *, kind="GOOGLE_WRITE"):
        """Atomically claim the one in-flight write lease for this document.

        Same-owner reentry is allowed. A competing owner gets
        ``DocumentWriteBusy`` before any page/API dispatch. An unresolved hold
        is still a hard ``DocumentWriteHeld``. The claim is released only by
        ``end_document_write``; it is never a durable UNKNOWN by itself.

        With a journal attached, the intent row is committed here -- before the
        caller can dispatch -- and a document left open by an earlier process
        refuses this write instead of quietly retrying over it.
        """
        key = tuple(document)
        self._require_write_allowed(key)
        root = self._document_root()
        with root._lock:
            holds = root._document_holds.get(key)
            if holds:
                raise DocumentWriteHeld(next(iter(holds.values()))[0], key)
            writers = root._document_writers.setdefault(key, {})
            if owner in writers:
                writers[owner] += 1
                return
            if writers:
                raise DocumentWriteBusy(key)
            intent_id = self._begin_write_intent(key, kind)
            writers[owner] = 1
            if intent_id is not None:
                root._write_intents[(key, owner)] = intent_id

    def end_document_write(self, document, owner):
        """Release this owner's in-flight write lease (idempotent)."""
        key = tuple(document)
        root = self._document_root()
        held_reason = None
        with root._lock:
            writers = root._document_writers.get(key)
            if not writers or owner not in writers:
                return
            writers[owner] -= 1
            settled = writers[owner] <= 0
            if settled:
                writers.pop(owner, None)
            if not writers:
                root._document_writers.pop(key, None)
            intent_id = root._write_intents.pop((key, owner), None) if settled else None
            holds = root._document_holds.get(key)
            if holds:
                held_reason = next(iter(holds.values()))[0]
        if intent_id is not None:
            # A document that still carries a hold must keep its intent open;
            # that is the only thing a restarted process can see.
            self._end_write_intent(key, intent_id, held_reason=held_reason)

    def document_hold(self, document):
        """Return the sanitized reason when this document has any active hold."""
        key = tuple(document)
        node = self
        seen = set()
        while node is not None:
            if id(node) in seen:
                raise RuntimeError("PAGE_ADMISSION_CYCLE")
            seen.add(id(node))
            with node._lock:
                holds = node._document_holds.get(key)
                if holds:
                    # Page closure is NOT evidence that an uncertain write
                    # settled. Only release_document(owner) may clear this.
                    return next(iter(holds.values()))[0]
            node = node._parent
        # A write left in flight by an earlier process is only visible here.
        journal = self._document_root()._write_journal
        if journal is None:
            return None
        try:
            return journal.open_reason(_intent_document_key(key))
        except Exception:  # noqa: BLE001 - an unreadable ledger must block writes
            return "WRITE_LEDGER_UNAVAILABLE"

    def require_document_writable(self, document):
        """Fail closed before any page creation or cell write on this document."""
        reason = self.document_hold(document)
        if reason is not None:
            raise DocumentWriteHeld(reason, document)


def bind_page_admission(browser, admission):
    """All clients of one runtime must bind the same admission before use."""
    old = getattr(browser, "_inso_page_admission", None)
    if old is not None and old is not admission:
        marker = ValueError("CDP_ADMISSION_REBIND_REFUSED")
        error = PageTargetOwnershipError((marker,))
        admission.invalidate(error)
        if isinstance(old, PageResourceAdmission):
            old.invalidate(error)
        browser._inso_page_resource_failed = True
        raise error from marker
    browser._inso_page_admission = admission
    if getattr(browser, "_inso_page_resource_failed", False) is True:
        admission.invalidate(PageTargetCleanupError(()))
    admission.require_open()


def _invalidate_page_resource(browser, error):
    browser._inso_page_resource_failed = True
    admission = getattr(browser, "_inso_page_admission", None)
    if isinstance(admission, PageResourceAdmission):
        admission.invalidate(error)


def _native_page_owner(page, lease):
    target_id, owner, context, browser = lease
    admission = getattr(browser, "_inso_page_admission", None)
    if isinstance(admission, PageResourceAdmission):
        admission.require_open()
    failure = None
    for _attempt in range(NATIVE_OWNER_PROOF_ATTEMPTS):
        if page.is_closed():
            return None  # A target that is gone owns nothing; the caller makes a new one.
        session = None
        detach_failure = None
        try:
            session = bounded_browser_call(context, "new_cdp_session", page)
            actual = bounded_browser_call(session, "send", "Target.getTargetInfo")["targetInfo"]["targetId"]
            if actual != target_id:
                # A different target answers for this wrapper: never adopt it and
                # never retry -- that is a real identity conflict, not a hiccup.
                marker = ValueError("TAB_TARGET_ID_MISMATCH")
                error = PageTargetOwnershipError((marker,))
                _invalidate_page_resource(browser, error)
                # Keep our own marker in the chain so the Owner-facing fault can
                # say *why* ownership was refused; the message is our code only.
                raise error from marker
            failure = None
        except PageTargetOwnershipError:
            raise
        except Exception as exc:  # noqa: BLE001 - every unanswered proof is classified below
            failure = exc
        finally:
            if session is not None:
                try:
                    bounded_browser_call(session, "detach")
                except Exception as exc:  # noqa: BLE001 - an undetached session is a leak
                    detach_failure = exc
        if detach_failure is not None:
            error = PageTargetCleanupError((detach_failure,))
            _invalidate_page_resource(browser, error)
            raise error from detach_failure
        if failure is None:
            break
        if not _transient_ownership_proof_failure(failure):
            break
        _LOG.warning("Native page ownership proof unanswered (%s); re-proving",
                     ownership_failure_marker(failure))
    if failure is not None:
        error = PageTargetOwnershipError((failure,))
        _invalidate_page_resource(browser, error)
        _LOG.warning("Native page ownership unproven: %s", ownership_failure_marker(failure))
        raise error from failure
    if isinstance(admission, PageResourceAdmission):
        admission.require_open()
    return owner


def page_is_owned(page: Any) -> bool:
    """True only for a target this client created and still holds a lease on.

    Scanning ``context.pages`` also enumerates the Owner's own tabs and pages of
    other modules. Those can never pass a native proof, so a scan must ask this
    first instead of treating them as an ownership *conflict* (measured
    2026-11-20: a foreign page in the shared Chrome stopped all business).
    """

    return getattr(page, "_inso_native_page_owner", None) is not None


def native_page_owner(page: Any) -> str | None:
    """Verify this client's factory-created target without evaluating its document.

    Explicit read-only actor capability. Does not replace legacy write-surface
    marker checks: clearing a Google/INSO marker must still quarantine that page.
    """
    if page.is_closed():
        return None
    lease = getattr(page, "_inso_native_page_owner", None)
    if lease is None:
        marker = ValueError("NATIVE_PAGE_LEASE_MISSING")
        # Our own call-site vocabulary only (never page text), so the next
        # occurrence is locatable from the log instead of guessed.
        caller = sys._getframe(1).f_code.co_name.replace("_", "-").strip("-").lower()[:20]
        logging.getLogger("inso.diagnostics").warning(
            "native lease missing", extra={"inso_step": "lease-missing-" + caller,
                                           "inso_cause": "ValueError"})
        raise PageTargetOwnershipError((marker,)) from marker
    return _native_page_owner(page, lease)


def page_owner(page: Any) -> str | None:
    """Read the legacy review/write-surface ownership marker, fail as before."""
    if page.is_closed():
        return None
    url = str(getattr(page, "url", ""))
    if url.startswith("about:blank#" + _OWNER_PREFIX):
        return url.split("#", 1)[1][len(_OWNER_PREFIX):]
    evaluate = getattr(page, "evaluate", None)
    name = bounded_browser_call(page, "evaluate", "() => window.name") if callable(evaluate) else None
    if isinstance(name, str) and name.startswith(_OWNER_PREFIX):
        return name[len(_OWNER_PREFIX):]
    return None


def mark_owned_page(page: Any, owner: str, *, timeout_ms=None) -> None:
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,40}", owner):
        raise ValueError("INVALID_TAB_OWNER")
    bounded_browser_call(page, "evaluate", "name => { window.name = name; }", _OWNER_PREFIX + owner, timeout_ms=timeout_ms)
    if page_owner(page) != owner:
        raise ValueError("TAB_OWNERSHIP_UNCONFIRMED")


def connect_cdp(chromium: Any, endpoint: str, **options: Any) -> Any:
    if isinstance(chromium, _SharedChromium):
        return chromium.connect_over_cdp(endpoint, **options)
    return connect_with_artifacts(chromium, endpoint, **options)


class _SharedChromium:
    """Chromium-shaped facade that hands back the already-attached browser."""

    def __init__(self, browser: Any, admission=None, delegate=None) -> None:
        self._browser, self._admission, self._delegate = browser, admission, delegate

    def connect_over_cdp(self, _url: str, **_kwargs: Any) -> Any:
        if self._admission is not None:
            self._admission.require_open()
        browser = (self._browser if self._browser is not None else
                   connect_with_artifacts(self._delegate, _url, **_kwargs))
        if self._admission is not None:
            bind_page_admission(browser, self._admission)
        return browser


class _SharedPlaywright:
    """Playwright-shaped facade around an existing CDP attachment.

    Playwright's synchronous API cannot be started twice in one thread, so a
    launcher that already holds a CDP Playwright instance must let the
    browser-backed research sources share it. This facade makes each client's
    existing ``playwright.chromium.connect_over_cdp(url)`` call return the shared
    browser instead of opening a second connection, and never stops the shared
    instance on exit.
    """

    def __init__(self, browser: Any, admission=None, owned_factory=None) -> None:
        self._browser, self._admission, self._owned_factory = browser, admission, owned_factory
        self.chromium = _SharedChromium(browser, admission)

    def __enter__(self) -> Self:
        if self._admission is not None:
            self._admission.require_open()
        if self._owned_factory is not None:
            playwright = self._owned_factory.__enter__()
            self.chromium = _SharedChromium(None, self._admission, playwright.chromium)
        return self

    def __exit__(self, *_exc: object) -> bool:
        if self._owned_factory is not None:
            return self._owned_factory.__exit__(*_exc)
        return False


def shared_playwright_factory(
    provider: Callable[[], tuple[Any, Any] | None] | None,
    *, admission: PageResourceAdmission | None = None,
) -> Callable[[], object]:
    """Build a ``playwright_factory`` that reuses a shared CDP attachment.

    ``provider`` is resolved on each call because the launcher may become ready
    only after the research service has been composed. It returns the live
    ``(playwright, browser)`` pair, or ``None`` when there is nothing to reuse --
    in which case the client falls back to its own connection, which is the
    correct behaviour outside the launcher.
    """

    def factory() -> object:
        if admission is not None:
            admission.require_open()
        shared = provider() if callable(provider) else provider
        if shared is not None:
            playwright, browser = shared
            if playwright is not None and browser is not None:
                try:
                    if browser.is_connected():
                        return _SharedPlaywright(browser, admission)
                except Exception as exc:  # noqa: BLE001 - a failed attach is retried, not fatal
                    _LOG.debug(
                        "shared CDP browser is not reusable (%s)", type(exc).__name__
                    )
        from playwright.sync_api import sync_playwright

        if admission is not None:
            return _SharedPlaywright(None, admission, sync_playwright())
        return sync_playwright()

    return factory


_MARKET_PAGES = ContextVar("market_owned_pages", default=None)
_MARKET_CHECKPOINT = ContextVar("market_read_checkpoint", default=lambda: None)


@contextmanager
def market_read_pages(owner, admission, *, recover_closed=False, checkpoint=lambda: None):
    """Thread-local scope around canonical clients, never a second page manager.

    Only pages created by new_background_page within this exact request can be
    retired. Shared resource uncertainty preserves pages and fails closed.
    """
    if not isinstance(admission, PageResourceAdmission) or _MARKET_PAGES.get() is not None:
        raise ValueError("INVALID_MARKET_PAGE_SCOPE")
    if not isinstance(owner, str) or not re.fullmatch(r"(?:market-[a-f0-9]{32}|mail-[a-f0-9]{12}-[a-f0-9]{16})", owner):
        raise ValueError("INVALID_MARKET_PAGE_SCOPE")
    admission.require_open()
    scope = (owner, admission, [])
    check_token = _MARKET_CHECKPOINT.set(checkpoint)
    token = _MARKET_PAGES.set(scope)
    try:
        yield
    finally:
        try:
            unexpectedly_closed = any(page.is_closed() and not getattr(page, "_inso_read_retired", False)
                                      for page in scope[2])
            for page in tuple(scope[2]):
                close_research_page(page)
            if recover_closed and unexpectedly_closed:
                raise ReadOnlyPageClosed("OWNED_READ_TAB_CLOSED")
            admission.require_open()
        finally:
            _MARKET_PAGES.reset(token)
            _MARKET_CHECKPOINT.reset(check_token)


def close_research_page(page):
    """Legacy close outside actors; exact owned read target proof inside actors."""
    scope = _MARKET_PAGES.get()
    if scope is None:
        page.close()
        return
    owner, admission, pages = scope
    admission.require_open()
    try:
        if not any(candidate is page for candidate in pages):
            raise PageTargetOwnershipError((ValueError("MARKET_PAGE_NOT_CREATED_BY_REQUEST"),))
        if page.is_closed():
            return
        if native_page_owner(page) != owner:
            raise PageTargetOwnershipError((ValueError("MARKET_NATIVE_OWNER_MISMATCH"),))
        # A changed nonempty marker can indicate a preserved human review page.
        # Native target proof survives legitimate navigation clearing window.name.
        if page_owner(page) not in (None, owner):
            raise PageTargetOwnershipError((ValueError("MARKET_PAGE_REASSIGNED"),))
        lease = page._inso_native_page_owner
        context, browser = lease[2:]
        if not any(candidate is not page and not candidate.is_closed() for candidate in context.pages):
            # Canonical last-tab protection. A neutral blank is deliberately not
            # owned by this request and must survive its teardown.
            token = _MARKET_PAGES.set(None)
            try:
                blank = new_background_page(browser, context, timeout_ms=10000)
                if blank is page or blank.is_closed() or blank.url != "about:blank":
                    raise PageTargetCleanupError(())
            finally:
                _MARKET_PAGES.reset(token)
        admission.require_open()
        page.close()
        page._inso_read_retired = True
        if not page.is_closed():
            raise PageTargetCleanupError(())
    except PageTargetCleanupError as fault:
        admission.invalidate(fault)
        raise
    except Exception as failure:
        fault = PageTargetCleanupError((failure,))
        admission.invalidate(fault)
        raise fault from failure


# Chromium's own statement that the target does not exist. Measured on Chrome 156
# through this exact client: both Target.getTargetInfo and Target.closeTarget raise
# ``playwright._impl._errors.Error`` with
# ``Protocol error (Target.closeTarget): No target with given id found``
# (target_handler.cc, kTargetNotFound). It is a positive protocol answer, so it can
# prove absence; nothing else may be inferred from a response body.
TARGET_NOT_FOUND = "No target with given id found"


def _is_missing_target(error):
    """True only for Chromium's explicit 'this target does not exist' answer."""
    return TARGET_NOT_FOUND in str(error)


def _close_created_target(session, target_id):
    try:
        response = bounded_browser_call(session, "send", "Target.closeTarget",
                                        {"targetId": target_id})
    except Exception as exc:
        if _is_missing_target(exc):
            # The page closed itself (or a navigation error tore the document
            # down). A target that no longer exists cannot be leaked, so cleanup
            # is complete instead of the shared page resources being declared
            # unusable until a program restart.
            return
        raise
    if not isinstance(response, dict) or response.get("success") is not True:
        # Any other answer - including an anomalous ``success:false`` - is not a
        # statement of absence. Mismatched ids, missing fields and transport
        # faults must keep failing closed.
        raise RuntimeError("CDP_TARGET_CLOSE_UNCONFIRMED")


def new_background_page(
    browser: Any,
    context: Any,
    *,
    timeout_ms: int,
    browser_context_id: str | None = None,
    owner: str | None = None,
) -> Any:
    """Return a tab in the attached context without foreground activation.

    Playwright ``context.new_page`` focuses Chrome and can restore a minimized
    dedicated window. CDP's background target preserves its window state.
    """

    admission = getattr(browser, "_inso_page_admission", None)
    scope = _MARKET_PAGES.get()
    if scope is not None:
        _MARKET_CHECKPOINT.get()()
        if admission is not scope[1] or owner not in (None, scope[0]):
            fault = PageTargetOwnershipError((ValueError("MARKET_PAGE_ADMISSION_MISMATCH"),))
            scope[1].invalidate(fault)
            raise fault
        owner = scope[0]
    if isinstance(admission, PageResourceAdmission):
        admission.require_open()
    if getattr(browser, "_inso_page_resource_failed", False) is True:
        raise PageTargetCleanupError(())
    if owner is not None and not re.fullmatch(r"[a-z][a-z0-9-]{1,40}", owner):
        raise ValueError("INVALID_TAB_OWNER")
    # A task/site owner is not unique per creation. Match a random creation URL
    # first, then prove the Page's native targetId before touching its document.
    initial_url = "about:blank#INSO_CREATE:" + uuid4().hex
    session = bounded_browser_call(browser, "new_browser_cdp_session", timeout_ms=timeout_ms)
    target_id: str | None = None
    creation_attempted = False
    failure = None
    cleanup_failures = []
    try:
        with context.expect_event("page", predicate=lambda page: page.url == initial_url,
                                  timeout=timeout_ms) as pending:
            # Keep both the user's selected tab and the OS foreground window.
            params = {"url": initial_url, "background": True, "focus": False}
            # A windowless bootstrap has no existing tab/window to reuse.
            # Ask Chrome to create that first window minimized, rather than
            # creating a normal window and hiding it after a visible flash.
            if not context.pages:
                params.update(newWindow=True, windowState="minimized")
            if browser_context_id is not None:
                params["browserContextId"] = browser_context_id
            creation_attempted = True
            target_id = bounded_browser_call(session, "send", "Target.createTarget", params, timeout_ms=timeout_ms)["targetId"]
            if not isinstance(target_id, str) or not target_id:
                target_id = None
                raise ValueError("CDP_TARGET_ID_MISSING")
        page = pending.value
        proof = bounded_browser_call(context, "new_cdp_session", page, timeout_ms=timeout_ms)
        proof_failure = None
        try:
            actual = bounded_browser_call(proof, "send", "Target.getTargetInfo", timeout_ms=timeout_ms)["targetInfo"]["targetId"]
            if actual != target_id:
                raise ValueError("TAB_TARGET_ID_MISMATCH")
        except BaseException as exc:
            proof_failure = exc
            raise
        finally:
            try:
                bounded_browser_call(proof, "detach", timeout_ms=timeout_ms)
            except Exception as cleanup:
                cleanup_failures.append(cleanup)
                if proof_failure is None:
                    raise
        if owner is not None:
            mark_owned_page(page, owner, timeout_ms=timeout_ms)
        # Keep exact about:blank for existing navigation-failure and last-tab
        # guards. Native identity below survives document/context transitions;
        # window.name remains only a compatibility/review-page marker.
        bounded_browser_call(page, "evaluate", "() => history.replaceState(null, '', 'about:blank')", timeout_ms=timeout_ms)
        if isinstance(admission, PageResourceAdmission):
            admission.require_open()
        if owner is not None:
            page._inso_native_page_owner = (target_id, owner, context, browser)
        if scope is not None:
            scope[2].append(page)
        return page
    except BaseException as exc:
        failure = exc
        if creation_attempted and target_id is None:
            error = PageTargetCreationUncertain((exc,))
            _invalidate_page_resource(browser, error)
            raise error from exc
        if target_id is not None:
            try:
                _close_created_target(session, target_id)
            except Exception as cleanup:  # noqa: BLE001 - converted to typed resource fault below
                cleanup_failures.append(cleanup)
        raise
    finally:
        try:
            bounded_browser_call(session, "detach")
        except Exception as cleanup:  # noqa: BLE001 - converted to typed resource fault below
            cleanup_failures.append(cleanup)
            if failure is None and target_id is not None:
                # A failed detach on the success path still invalidates return.
                try:
                    _close_created_target(session, target_id)
                except Exception as close:  # noqa: BLE001 - converted to typed resource fault below
                    cleanup_failures.append(close)
        if cleanup_failures:
            error = PageTargetCleanupError(cleanup_failures)
            _invalidate_page_resource(browser, error)
            raise error from (failure or cleanup_failures[0])
