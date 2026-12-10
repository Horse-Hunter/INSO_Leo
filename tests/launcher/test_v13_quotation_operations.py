from types import SimpleNamespace

import pytest

from src.inso.session import BrowserOwnership
from src.launcher.browser_bootstrap import BrowserHandle
from src.launcher.v13_quotation import V13QuotationOperations
from src.research.cdp_pages import PageTargetOwnershipError
from src.workflow.v12_faults import FaultScope, V12Fault
from tests.inso.test_v12_session import make_lease
from tests.launcher.test_inso_session import (
    FakeBrowser,
    FakeContext,
    FakePlaywright,
    _Login,
    _LoginPage,
)
from tests.workflow.test_v13_quotation import WS, cycle


def test_adapter_reuses_owned_lease_and_closes_only_order_page():
    leases, calls = [], []
    handle = SimpleNamespace(owned=False)
    def attach(endpoint, received, **kwargs):
        assert endpoint == "http://127.0.0.1:9222" and received is handle
        assert kwargs["fresh_page"] and kwargs["login"] is login
        lease, browser, context, page = make_lease(BrowserOwnership.REUSED, owns_operation_page=True)
        leases.append((lease, browser, context, page))
        calls.append(kwargs["cycle_id"])
        return SimpleNamespace(owns_operation_page=True,
            operation_access=lambda: lease.adapter_access("quotation"),
            close_owned_operation_tab=lambda: lease.adapter_access("quotation").close_owned_operation_tab())
    login = object()
    operations = V13QuotationOperations(browser_handle=handle, login=login, attach=attach)
    for inquiry_id in ("original-1", "original-2"):
        access = operations.open(inquiry_id)
        assert access.operation_page().page is leases[-1][3]
        operations.close()
    assert calls == ["original-1", "original-2"]
    assert leases[0][3] is not leases[1][3]
    for _, browser, context, page in leases:
        assert page.closed
        assert browser.connected and browser.close_count == 0
        assert not context.closed and not context.pages[1].closed


@pytest.mark.parametrize("challenge", ["CAPTCHA", "手机验证码", "设备验证"])
def test_actual_rfq002_authentication_keeps_human_page_in_v13_cycle(monkeypatch, challenge):
    context = FakeContext()
    existing = tuple(context.pages)
    page = _LoginPage(context, body_text=challenge)
    def fresh():
        context.pages.append(page)
        return page
    monkeypatch.setattr(context, "new_page", fresh)
    browser = FakeBrowser([context])
    playwright = FakePlaywright(browser)
    closures = []
    handle = BrowserHandle(owned=False, browser=browser, playwright=playwright,
                           close_fn=lambda: closures.append("browser"),
                           cleanup_fn=lambda: closures.append("profile"))
    operations = V13QuotationOperations(browser_handle=handle, login=_Login())
    service, _, quotes, waits = cycle([])
    service._operations = operations
    with pytest.raises(V12Fault) as raised:
        service.run(WS)
    assert raised.value.scope is FaultScope.GLOBAL_STOP
    assert raised.value.reason == "INSO_AUTHENTICATION_REQUIRED"
    operations.close()
    assert page in context.pages and not page.closed and page.clicks == 0
    assert all(not p.closed for p in existing)
    assert browser.connected and browser.contexts == [context]
    assert closures == [] and playwright.stop_count == 1
    assert quotes.calls == [] and waits == []


def test_midquery_lost_shell_identity_is_not_reported_as_a_login_problem():
    """Production 2026-11-22 07:27: an unverifiable shell was read as "go verify".

    A quotation read whose lease had lost its verified page identity became
    INSO_AUTHENTICATION_REQUIRED, the GUI told the Owner to finish an INSO
    verification that was never asked for, and the program stopped for 82
    minutes. Nothing in that event was a login verdict: no challenge, no login
    attempt, and the next cycle read the same rows with no login at all.

    The safety behaviour is unchanged -- an unverifiable tab is preserved, never
    closed, and the run still stops -- but it now names the page problem it
    actually has instead of sending the Owner to check a login.
    """

    from src.inso.quotation_read import InsoQuotationReader
    lease, browser, context, page = make_lease(BrowserOwnership.REUSED, owns_operation_page=True)
    class History:
        def __init__(self, frame):
            pass
        def query_exact_response(self, target, **kwargs):
            page.valid = False  # Challenge/login invalidates the shared leased shell.
            return {"rows": []}
    operations = V13QuotationOperations(browser_handle=SimpleNamespace(owned=False), login=object(),
        attach=lambda *a, **kw: SimpleNamespace(owns_operation_page=True,
            operation_access=lambda: lease.adapter_access("quotation"),
            close_owned_operation_tab=lambda: lease.adapter_access("quotation").close_owned_operation_tab()))
    service, _, _, waits = cycle([])
    service._operations, service._quotes = operations, InsoQuotationReader(page_factory=History)
    with pytest.raises(V12Fault) as raised:
        service.run(WS)
    assert raised.value.scope is FaultScope.GLOBAL_STOP
    assert raised.value.reason == "INSO_OPERATION_NOT_CLOSED"
    operations.close()
    assert not page.closed and browser.connected and not context.closed
    assert waits == []


def test_a_preserved_tab_after_a_lost_shell_reports_the_page_problem():
    """The next stage must not turn "I kept an unverifiable tab" into a login stop."""

    lease, _, _, page = make_lease(BrowserOwnership.REUSED, owns_operation_page=True)
    operations = V13QuotationOperations(browser_handle=SimpleNamespace(owned=False), login=object(),
        attach=lambda *a, **kw: SimpleNamespace(owns_operation_page=True,
            operation_access=lambda: lease.adapter_access("quotation"),
            close_owned_operation_tab=lambda: lease.adapter_access("quotation").close_owned_operation_tab()))
    operations.open("first")
    operations.preserve("INSO_OPERATION_NOT_CLOSED")
    with pytest.raises(V12Fault) as raised:
        operations.open("second")
    assert raised.value.reason == "INSO_OPERATION_NOT_CLOSED"
    assert not page.closed


def test_adapter_rejects_owned_browser_and_overlapping_operations():
    with pytest.raises(ValueError):
        V13QuotationOperations(browser_handle=SimpleNamespace(owned=True), login=object())
    operations = V13QuotationOperations(browser_handle=SimpleNamespace(owned=False), login=object())
    operations._session = object()
    with pytest.raises(V12Fault) as raised:
        operations.open("next-order")
    assert raised.value.reason == "INSO_OPERATION_NOT_CLOSED"


def test_failed_owned_tab_close_blocks_the_next_order():
    lease, _, _, page = make_lease(BrowserOwnership.REUSED, owns_operation_page=True)
    operations = V13QuotationOperations(browser_handle=SimpleNamespace(owned=False), login=object(),
        attach=lambda *a, **kw: SimpleNamespace(owns_operation_page=True,
            operation_access=lambda: lease.adapter_access("quotation"),
            close_owned_operation_tab=lambda: None))
    operations.open("original-1")
    with pytest.raises(V12Fault) as raised:
        operations.close()
    assert raised.value.scope is FaultScope.GLOBAL_STOP
    assert raised.value.reason == "INSO_OPERATION_NOT_CLOSED"
    with pytest.raises(V12Fault):
        operations.open("original-2")
    assert not page.closed


@pytest.fixture
def retained_browser():
    """Exercise real login, native menu proof and pinned leases, without CDP."""
    context = FakeContext()
    class OwnedLoginPage(_LoginPage):
        def evaluate(self, script, arg=None):
            if 'window.name = name' in script:
                self.owner_name = arg
            elif 'window.name' in script:
                return getattr(self, 'owner_name', '')
            else:
                return super().evaluate(script)
    def new_page():
        page = OwnedLoginPage(context)
        context.pages.append(page)
        return page
    context.new_page = new_page
    browser = FakeBrowser([context])
    return BrowserHandle(owned=False, browser=browser, playwright=FakePlaywright(browser)), context


def test_poll_two_worksheets_close_finished_tab_and_prove_each_on_fresh_tab(retained_browser):
    from src.launcher.v13_quotation import (
        quotation_operation_scope,
        quotation_operations,
    )
    handle, context = retained_browser
    original = tuple(context.pages)
    with quotation_operation_scope():
        first = quotation_operations(browser_handle=handle, login=_Login())
        page = first.open('2026-order').operation_page().page
        first.close()
        second = quotation_operations(browser_handle=handle, login=_Login())
        assert second is first
        before = list(page.gotos)
        second_page = second.open('SHAHAB-order').operation_page().page
        assert second_page is not page
        assert page.closed and page.menu_clicks == 1 and page.gotos == before
        assert second_page.menu_clicks == 1 and not second_page.closed
        second.close()
    assert second_page.closed and all(not p.closed for p in original)
    with quotation_operation_scope():
        third = quotation_operations(browser_handle=handle, login=_Login())
        next_page = third.open('next-poll').operation_page().page
        third.close()
        assert next_page is not page
    assert next_page.closed and handle.browser.connected


def test_new_quotation_leaves_unowned_preceding_tab_untouched(retained_browser):
    from src.launcher.v13_quotation import (
        quotation_operation_scope,
        quotation_operations,
    )

    handle, context = retained_browser
    with quotation_operation_scope():
        operation = quotation_operations(browser_handle=handle, login=_Login())
        page = operation.open('first').operation_page().page
        operation.close()
        page.owner_name = ''
        before = list(page.gotos)
        tabs = tuple(context.pages)
        with pytest.raises(PageTargetOwnershipError):
            operation.open('second')
        assert tuple(context.pages) == tabs
        assert page.gotos == before and not page.closed
    assert not page.closed


def test_new_quotation_requires_verified_close_before_starting_the_next(retained_browser, monkeypatch):
    from src.launcher.v13_quotation import (
        quotation_operation_scope,
        quotation_operations,
    )

    handle, context = retained_browser
    with quotation_operation_scope():
        operation = quotation_operations(browser_handle=handle, login=_Login())
        page = operation.open('first').operation_page().page
        operation.close()
        monkeypatch.setattr(type(operation._session), 'close_owned_operation_tab', lambda self: None)
        tabs = tuple(context.pages)
        with pytest.raises(V12Fault, match='INSO_OPERATION_NOT_CLOSED'):
            operation.open('second')
        assert operation._protected and tuple(context.pages) == tabs and not page.closed


def test_lost_inso_menu_is_quarantined_and_next_order_gets_fresh_login(retained_browser):
    from src.launcher.v13_quotation import (
        quotation_operation_scope,
        quotation_operations,
    )
    handle, _context = retained_browser
    with quotation_operation_scope():
        operation = quotation_operations(browser_handle=handle, login=_Login())
        old = operation.open('first').operation_page().page
        operation.close()
        old.frames = [old.main_frame]  # Previous stage left an unexpected menu.
        before = list(old.gotos)
        new = operation.open('second').operation_page().page
        operation.close()
        assert new is not old and new.menu_clicks == 1
        assert old.gotos == before and not old.closed
    assert new.closed and not old.closed


def test_protected_quotation_page_not_reused_next_stage_then_existing_auth_stop(retained_browser):
    from src.launcher.v13_quotation import (
        quotation_operation_scope,
        quotation_operations,
    )
    handle, context = retained_browser
    with quotation_operation_scope():
        operation = quotation_operations(browser_handle=handle, login=_Login())
        old = operation.open('first').operation_page().page
        operation.preserve()
        next_operation = quotation_operations(browser_handle=handle, login=_Login())
        assert next_operation is not operation
        create = context.new_page
        def challenge():
            page = create()
            page.body_text = 'CAPTCHA'
            return page
        context.new_page = challenge
        with pytest.raises(V12Fault, match='INSO_AUTHENTICATION_REQUIRED'):
            next_operation.open('second')
        human = context.pages[-1]
        assert human is not old and human.clicks == 0
    assert not human.closed and not old.closed


def test_quotation_scope_closes_normal_page_on_later_stage_failure(retained_browser):
    from src.launcher.v13_quotation import (
        quotation_operation_scope,
        quotation_operations,
    )
    handle, _ = retained_browser
    with pytest.raises(RuntimeError), quotation_operation_scope():
        operation = quotation_operations(browser_handle=handle, login=_Login())
        page = operation.open('first').operation_page().page
        operation.close()
        raise RuntimeError('synthetic later failure')
    assert page.closed and handle.browser.connected


def test_failed_query_reset_physically_closes_before_retry_inside_poll(retained_browser):
    from src.launcher.v13_quotation import (
        quotation_operation_scope,
        quotation_operations,
    )
    handle, _ = retained_browser
    with quotation_operation_scope():
        operation = quotation_operations(browser_handle=handle, login=_Login())
        first = operation.open('first-attempt').operation_page().page
        operation.reset()
        assert first.closed  # run_inso_query waits only AFTER this callback.
        next_page = operation.open('retry').operation_page().page
        assert next_page is not first
        operation.close()
    assert next_page.closed


def test_a_login_page_that_did_not_load_is_not_a_human_challenge():
    """2026-11-21 23:27: the guard reported DEAD because the page never loaded.

    The notification said "ERP 会话失效或需要验证码" and the run stopped, while
    the reason code was LOGIN_PAGE_UNAVAILABLE -- a page/network failure. The
    module handler already defers an InsoAuthenticationError as "waiting for
    INSO" and only marks a manual wait for the four codes that need a human, so
    the adapter must let this one through instead of wrapping it in GLOBAL_STOP.
    """

    from src.launcher.inso_session import InsoAuthenticationError

    operations = V13QuotationOperations(
        browser_handle=SimpleNamespace(owned=False), login=object()
    )

    with pytest.raises(InsoAuthenticationError) as raised:
        operations._session_failure(
            InsoAuthenticationError("LOGIN_PAGE_UNAVAILABLE"), preserve=True
        )

    assert raised.value.reason_code == "LOGIN_PAGE_UNAVAILABLE"
    assert not operations._protected


@pytest.mark.parametrize("code", [
    "MANUAL_VERIFICATION_REQUIRED", "CREDENTIAL_REJECTED",
])
def test_a_real_login_verdict_still_stops_the_run(code):
    from src.launcher.inso_session import InsoAuthenticationError

    operations = V13QuotationOperations(
        browser_handle=SimpleNamespace(owned=False), login=object()
    )

    with pytest.raises(V12Fault) as raised:
        operations._session_failure(InsoAuthenticationError(code), preserve=True)

    assert raised.value.scope is FaultScope.GLOBAL_STOP
    assert raised.value.reason == "INSO_AUTHENTICATION_REQUIRED"
    assert operations._protected


@pytest.mark.parametrize(("code", "expected", "error_type", "protected"), [
    ("AUTHENTICATION_REQUIRED", "INSO_LOGIN_UNVERIFIED", "session", False),
    ("SESSION_IDENTITY_UNVERIFIED", "INSO_OPERATION_NOT_CLOSED", "resource", True),
])
def test_quotation_entry_uses_actual_failure_class(code, expected, error_type, protected):
    from src.launcher.backend import (
        _is_transient_inso_session_failure,
        _website_failure,
    )
    from src.launcher.inso_session import InsoAuthenticationError

    def attach(*args, **kwargs):
        raise InsoAuthenticationError(code)

    operations = V13QuotationOperations(
        browser_handle=SimpleNamespace(owned=False), login=object(), attach=attach,
    )
    with pytest.raises(InsoAuthenticationError if error_type == "session" else V12Fault,
                       match=expected) as raised:
        operations.open("quote")
    assert operations._protected is protected
    if error_type == "session":
        assert raised.value.__context__ is None
        assert _is_transient_inso_session_failure(raised.value)
        assert _website_failure(raised.value) == "INSO"


def test_unconfirmed_page_cleanup_reaches_the_module_boundary_unchanged():
    expected = PageTargetOwnershipError((ValueError("ownership could not be verified"),))

    def attach(*args, **kwargs):
        raise expected

    operations = V13QuotationOperations(
        browser_handle=SimpleNamespace(owned=False), login=object(), attach=attach,
    )
    with pytest.raises(PageTargetOwnershipError) as raised:
        operations.open("quote")
    assert raised.value is expected
