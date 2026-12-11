"""Bom.Ai read-only historical-price adapter and section-scoped parser."""

from __future__ import annotations

import contextlib
import html as html_module
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from time import monotonic, sleep
from typing import Protocol
from urllib.parse import quote, urlsplit

from src.core.mpn import lookup_mpn_query

from .cdp_pages import close_research_page, connect_cdp, new_background_page
from .fx import UsdRmbProvider, UsdRmbQuote
from .site_login import (
    REJECTED_PASSWORD_TEXT,
    LoginCheckbox,
    LoginForm,
    SiteLoginError,
    await_login_outcome,
    submit_login_form,
)
from .source_contracts import (
    EvidenceField,
    MpnMatchKind,
    PriceCandidate,
    ResearchSource,
    SourceEvidence,
    SourceOutcome,
    SourceResult,
    calendar_month_cutoff,
    price_source_mpn_match,
)

BOM_AI_SITE_ID = "bom.ai"


@dataclass(frozen=True, slots=True)
class BomAiLogin:
    username: str = field(repr=False)
    password: str = field(repr=False)
    company: str | None = field(default=None, repr=False)


class BomAiCredentialProvider(Protocol):
    def get_login(self, site_id: str) -> BomAiLogin | None: ...


@dataclass(frozen=True, slots=True)
class BomAiPriceRecord:
    mpn: str
    raw_price: Decimal
    observed_at: datetime
    currency: str = "RMB"
    is_current: bool = False
    currency_confirmed: bool = True

    def __post_init__(self) -> None:
        if not self.raw_price.is_finite() or self.raw_price <= 0:
            raise ValueError("raw_price must be finite and positive")
        if self.currency not in {"RMB", "CNY", "USD"}:
            raise ValueError("currency must be RMB, CNY, or USD")

    @property
    def unit_price_rmb(self) -> Decimal:
        """Compatibility accessor for RMB-only records."""

        if self.currency not in {"RMB", "CNY"}:
            raise ValueError("USD record is not normalized yet")
        return self.raw_price


@dataclass(frozen=True, slots=True)
class BomAiCapture:
    records: tuple[BomAiPriceRecord, ...]
    url: str
    captured_at: datetime


@dataclass(frozen=True, slots=True)
class BomAiRawPage:
    html: str = field(repr=False)
    url: str
    captured_at: datetime


class BomAiClientError(RuntimeError):
    def __init__(self, code: str, source_url: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.source_url = source_url


class BomAiAuthenticatedClient(Protocol):
    def fetch_price_records(self, mpn: str) -> BomAiCapture: ...


class BomAiAuthenticatedBrowser(Protocol):
    def fetch_price_page(self, mpn: str, login: BomAiLogin) -> BomAiRawPage: ...


_H3 = re.compile(r"<h3[^>]*>(.*?)</h3>", re.IGNORECASE | re.DOTALL)
_DATA = re.compile(r"<data(?:\s[^>]*)?>(.*?)</data>", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"<[^>]+>")
_CHINA_TZ = timezone(timedelta(hours=8))


def _child_text(block: str, tag: str) -> str | None:
    match = re.search(
        rf"<{tag}(?:\s[^>]*)?>(.*?)</{tag}>",
        block,
        re.IGNORECASE | re.DOTALL,
    )
    return None if match is None else _TAG.sub("", match.group(1)).strip()


def _parse_price(value: str) -> tuple[Decimal, str]:
    compact = unicodedata.normalize("NFKC", html_module.unescape(value)).strip()
    upper = compact.upper()
    currency = "USD" if "$" in compact or "USD" in upper else "RMB"
    numeric = re.sub(r"(?i)USD|RMB|CNY|US\$|[$¥￥,\s]", "", compact)
    try:
        price = Decimal(numeric)
    except InvalidOperation as exc:
        raise BomAiClientError("PRICE_RECORD_UNPARSEABLE") from exc
    if not price.is_finite() or price <= 0:
        raise BomAiClientError("PRICE_RECORD_UNPARSEABLE")
    return price, currency


def _price_currencies(value: str) -> set[str]:
    text = unicodedata.normalize("NFKC", html_module.unescape(value)).upper()
    result = set()
    if "$" in text or "USD" in text:
        result.add("USD")
    if any(unit in text for unit in ("RMB", "CNY", "¥")):
        result.add("RMB")
    return result


_DISPLAY_PRICE = re.compile(
    r'''<(?P<tag>[a-z][\w:-]*)\b[^>]*\bclass=["'](?P<classes>[^"']*\bbom_showunit_price\b[^"']*)["'][^>]*>'''
    r'''(?P<price>.*?)</(?P=tag)\s*>''', re.IGNORECASE | re.DOTALL,
)


def _quote_price(raw_price: str, block: str | None = None) -> tuple[Decimal, str, bool]:
    """Pair the SAME model/offer block's displayed currency with its data price.

    Bare legacy data retains its old RMB value for ordinary V1.4 compatibility,
    but is explicitly unconfirmed and cannot enter the TP price pool.
    """
    price, currency = _parse_price(raw_price)
    raw_units = _price_currencies(raw_price)
    confirmed = len(raw_units) == 1
    if block is not None:
        displayed = [m for m in _DISPLAY_PRICE.finditer(block) if "bom_showunit_price" in m.group("classes").split()]
        quote_rows = [d for d in _DATA.findall(block) if _child_text(d, "quotePrice")]
        if displayed:
            if len(displayed) != 1 or len(quote_rows) != 1:
                return price, currency, False
            match = displayed[0]
            if re.search(r'''\bhidden\b|display\s*:\s*none|visibility\s*:\s*hidden''', match.group(0), re.IGNORECASE):
                return price, currency, False
            text = _TAG.sub("", match.group("price"))
            units = _price_currencies(text)
            if len(units) != 1:
                return price, currency, False
            try:
                shown_price, shown_currency = _parse_price(text)
            except BomAiClientError:
                return price, currency, False
            if shown_price != price or raw_units and raw_units != units:
                return price, currency, False
            return price, shown_currency, True
    return price, currency, confirmed


def parse_bom_ai_price_records(
    html: str, target_mpn: str, *, captured_at: datetime | None = None,
) -> tuple[BomAiPriceRecord, ...]:
    """Parse only quote blocks belonging to matching lower-page MPN sections."""

    cloud_start = html.find("bom_cloud_block")
    if cloud_start >= 0:
        records: list[BomAiPriceRecord] = []
        cloud_html = html[cloud_start:]
        blocks = re.findall(
            r'<aside\b[^>]*class="[^"]*stock-view[^"]*"[^>]*>.*?</aside>',
            cloud_html,
            re.IGNORECASE | re.DOTALL,
        )
        if not blocks:
            raise BomAiClientError("RESULT_IDENTITY_MISSING")
        for block in blocks:
            model = re.search(
                r'<div\b[^>]*class="[^"]*\bmodel\b[^"]*"[^>]*\btitle="([^"]+)"',
                block,
                re.IGNORECASE,
            )
            if model is None:
                continue
            section_mpn = html_module.unescape(model.group(1)).strip()
            if price_source_mpn_match(target_mpn, section_mpn) is None:
                continue
            for data in _DATA.findall(block):
                raw_price = _child_text(data, "quotePrice")
                raw_date = _child_text(data, "quoteDate")
                if not raw_price or "*" in raw_price:
                    continue
                price, currency, confirmed = _quote_price(raw_price, block)
                try:
                    if raw_date:
                        observed = datetime.strptime(raw_date, "%Y/%m/%d %H:%M:%S").replace(tzinfo=_CHINA_TZ)
                    elif captured_at is not None and re.search(r"实时报价|当前报价|现价", _TAG.sub("", data)):
                        observed = captured_at
                    else:
                        continue
                except ValueError as exc:
                    raise BomAiClientError("PRICE_RECORD_UNPARSEABLE") from exc
                records.append(
                    BomAiPriceRecord(
                        section_mpn, price, observed.astimezone(UTC), currency, not bool(raw_date), confirmed
                    )
                )
        return tuple(records)

    headings = list(_H3.finditer(html))
    if not headings:
        raise BomAiClientError("RESULT_IDENTITY_MISSING")
    records: list[BomAiPriceRecord] = []
    for index, heading in enumerate(headings):
        section_mpn = _TAG.sub("", heading.group(1)).strip()
        if price_source_mpn_match(target_mpn, section_mpn) is None:
            continue
        section_end = (
            headings[index + 1].start() if index + 1 < len(headings) else len(html)
        )
        section = html[heading.end() : section_end]
        for block in _DATA.findall(section):
            raw_price = _child_text(block, "quotePrice")
            raw_date = _child_text(block, "quoteDate")
            if raw_price is None and raw_date is None:
                continue
            if (
                not raw_price
                or "{{" in raw_price
                or (raw_date and "{{" in raw_date)
            ):
                continue
            price, currency, confirmed = _quote_price(raw_price)
            try:
                if raw_date:
                    observed = datetime.strptime(raw_date, "%Y/%m/%d %H:%M:%S").replace(tzinfo=_CHINA_TZ)
                elif captured_at is not None and re.search(r"实时报价|当前报价|现价", _TAG.sub("", block)):
                    observed = captured_at
                else:
                    continue
            except ValueError as exc:
                raise BomAiClientError("PRICE_RECORD_UNPARSEABLE") from exc
            records.append(
                BomAiPriceRecord(
                    section_mpn,
                    price,
                    observed.astimezone(UTC),
                    currency,
                    not bool(raw_date),
                    confirmed,
                )
            )
    return tuple(records)


class BomAiCredentialedClient:
    """Join injected credential and browser capabilities without persisting secrets."""

    def __init__(
        self,
        credential_provider: BomAiCredentialProvider,
        browser: BomAiAuthenticatedBrowser,
    ) -> None:
        self._credential_provider = credential_provider
        self._browser = browser

    def fetch_price_records(self, mpn: str) -> BomAiCapture:
        login = self._credential_provider.get_login(BOM_AI_SITE_ID)
        if login is None:
            raise BomAiClientError("CREDENTIALS_UNAVAILABLE")
        page = self._browser.fetch_price_page(mpn, login)
        if urlsplit(page.url).scheme != "https" or not _is_bom_ai_host(page.url):
            raise BomAiClientError("UNEXPECTED_RESPONSE_HOST", page.url)
        return BomAiCapture(
            parse_bom_ai_price_records(page.html, mpn, captured_at=page.captured_at),
            page.url,
            page.captured_at,
        )


_BOM_AI_CHALLENGE_MARKERS = (
    "captcha",
    "验证码",
    "安全验证",
    "一次性密码",
    "otp",
)


def _is_bom_ai_host(url: str) -> bool:
    try:
        hostname = urlsplit(url).hostname
    except ValueError:
        return False
    if hostname is None:
        return False
    normalized = hostname.casefold()
    return normalized == "bom.ai" or normalized.endswith(".bom.ai")


def _reject_bom_ai_challenge(visible_text: str, url: str) -> None:
    folded = visible_text.casefold()
    if any(marker in folded for marker in _BOM_AI_CHALLENGE_MARKERS):
        raise BomAiClientError("INTERACTIVE_CHALLENGE_REQUIRED", url)


@dataclass(frozen=True, slots=True)
class BomAiBrowserConfig:
    """Runtime URLs and selectors for the approved read-only Bom.Ai screen.

    The observed DOM is not part of the durable Research contract, so every
    URL and selector is supplied through local, Git-ignored, non-secret runtime
    configuration instead of being hard-coded here.
    """

    login_url: str
    result_url_template: str
    username_selector: str
    password_selector: str
    login_button_selector: str
    company_selector: str | None = None
    post_login_ready_selector: str | None = None

    def __post_init__(self) -> None:
        if urlsplit(self.login_url).scheme != "https" or not _is_bom_ai_host(
            self.login_url
        ):
            raise ValueError("Bom.Ai login_url must be HTTPS on bom.ai")
        if "{mpn}" not in self.result_url_template:
            raise ValueError("Bom.Ai result_url_template must contain {mpn}")
        probe = self.result_url_template.replace("{mpn}", "PROBE")
        if urlsplit(probe).scheme != "https" or not _is_bom_ai_host(probe):
            raise ValueError(
                "Bom.Ai result_url_template must resolve to HTTPS on bom.ai"
            )
        required = (
            self.username_selector,
            self.password_selector,
            self.login_button_selector,
        )
        if any(not value.strip() for value in required):
            raise ValueError("Bom.Ai login selectors must not be blank")
        for name, value in (
            ("company_selector", self.company_selector),
            ("post_login_ready_selector", self.post_login_ready_selector),
        ):
            if value is not None and not value.strip():
                raise ValueError(f"Bom.Ai {name} must not be blank when present")

    def result_url(self, mpn: str) -> str:
        """Build the target page from the complete source model."""

        return self.result_url_template.replace(
            "{mpn}", quote(lookup_mpn_query(mpn), safe="")
        )


def bom_ai_login_form(config: BomAiBrowserConfig) -> LoginForm:
    """This deployment's sign-in form, addressed by the configured selectors.

    Bom.Ai's sign-in is a layered modal, but every field it shows carries a
    document-unique id, so the shared page-level filling is exact here.
    """

    return LoginForm(
        username=config.username_selector,
        password=config.password_selector,
        submit=config.login_button_selector,
        company=config.company_selector,
        rejection=REJECTED_PASSWORD_TEXT,
        # Owner rule (2026-10-01): tick "30天内免登录" and "记住密码" before
        # signing in. Both controls are addressed by their *visible label*:
        # measured live, ``#freelogin`` and ``#rememberPassword`` report
        # ``is_visible() == True`` while sitting at x = -119469, parked off the
        # viewport -- clicking the input would act on something no human could
        # reach, and ticking the "记住密码" box again would turn it *off* (it
        # defaults to on), which is why the state is read first.
        options=(
            LoginCheckbox(control='text="30天内免登录"'),
            LoginCheckbox(control='text="记住密码"'),
        ),
    )


def sign_in_bom_ai(
    page: object,
    *,
    config: BomAiBrowserConfig,
    login: BomAiLogin | None,
    timeout_ms: int,
    wait: Callable[[float], None] = sleep,
    clock: Callable[[], float] = monotonic,
) -> bool:
    """Complete Bom.Ai's ordinary login when the open page still offers it.

    Returns ``False`` when the page shows no login link, which means the tab is
    already signed in -- the caller's own page is then left exactly as it was.
    The modal is opened, the account tab chosen and the form submitted here, so
    the sell sweep signs in exactly the way a price read does.
    """

    form = bom_ai_login_form(config)
    login_link = page.locator("a.bom_layer_login:visible")  # type: ignore[attr-defined]
    if login_link.count() == 0:
        return False
    if login is None:
        raise SiteLoginError("CREDENTIALS_UNAVAILABLE")
    login_link.first.click()
    modal = page.locator(".layui-layer:visible").last  # type: ignore[attr-defined]
    _reject_bom_ai_challenge(modal.inner_text(), page.url)  # type: ignore[attr-defined]
    account_tab = modal.get_by_text("账号登录", exact=True)
    if account_tab.count() != 1:
        raise SiteLoginError("RESULT_CHANGED")
    account_tab.click()
    if config.company_selector is not None and login.company is None:
        raise SiteLoginError("CREDENTIALS_UNAVAILABLE")
    submit_login_form(
        page,
        form=form,
        login=login,
        timeout_ms=timeout_ms,
    )
    await_login_outcome(
        page,
        form=form,
        is_login_page=lambda candidate: bool(
            candidate.locator(config.username_selector + ":visible").count()
        ),
        timeout_ms=timeout_ms,
        wait=wait,
        clock=clock,
    )
    _reject_bom_ai_challenge(
        page.locator("body").inner_text(),  # type: ignore[attr-defined]
        page.url,  # type: ignore[attr-defined]
    )
    if modal.locator(config.username_selector + ":visible").count():
        raise SiteLoginError("LOGIN_NOT_CONFIRMED")
    return True


class CdpBomAiAuthenticatedBrowser:
    """Use the Owner's ordinary Chrome session for the logged-in cloud-price page."""

    def __init__(
        self,
        config: BomAiBrowserConfig,
        *,
        cdp_url: str = "http://127.0.0.1:9222",
        timeout_ms: int = 45_000,
        settle_ms: int = 2_000,
        playwright_factory: Callable[[], object] | None = None,
    ) -> None:
        if urlsplit(cdp_url).hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Bom.Ai CDP endpoint must be loopback")
        self._config = config
        self._cdp_url = cdp_url
        self._timeout_ms = timeout_ms
        self._settle_ms = settle_ms
        self._playwright_factory = playwright_factory

    @property
    def _login_form(self) -> LoginForm:
        """This deployment's form, addressed by the configured selectors."""

        return bom_ai_login_form(self._config)

    def fetch_price_page(self, mpn: str, login: BomAiLogin) -> BomAiRawPage:
        target_url = self._config.result_url(mpn)
        factory = self._playwright_factory
        if factory is None:
            try:
                from playwright.sync_api import sync_playwright
            except ImportError as exc:
                raise BomAiClientError("PLAYWRIGHT_NOT_INSTALLED") from exc
            factory = sync_playwright
        created_page = False
        page = None
        try:
            with factory() as playwright:  # type: ignore[attr-defined]
                browser = connect_cdp(
                    playwright.chromium, self._cdp_url, timeout=self._timeout_ms
                )
                context = browser.contexts[0]
                # Owner rule (2026-10-01): every call opens its own tab, makes
                # sure it is signed in, does its work, and gives the tab back.
                page = new_background_page(
                    browser, context, timeout_ms=self._timeout_ms
                )
                created_page = True
                page.goto(target_url, wait_until="domcontentloaded", timeout=self._timeout_ms)
                page.wait_for_timeout(self._settle_ms)
                if not _is_bom_ai_host(page.url):
                    raise BomAiClientError("UNEXPECTED_NAVIGATION_HOST", page.url)
                _reject_bom_ai_challenge(page.locator("body").inner_text(), page.url)
                self._login_once_if_required(page, login, target_url)
                if page.locator("a.bom_layer_login:visible").count():
                    raise BomAiClientError("LOGIN_NOT_CONFIRMED", page.url)
                return BomAiRawPage(page.content(), page.url, datetime.now(UTC))
        except BomAiClientError:
            raise
        except Exception as exc:
            raise BomAiClientError("BROWSER_FAILURE", target_url) from exc
        finally:
            if created_page and page is not None:
                with contextlib.suppress(Exception):
                    close_research_page(page)

    def _login_once_if_required(
        self, page: object, login: BomAiLogin, target_url: str
    ) -> None:
        try:
            signed_in = sign_in_bom_ai(
                page,
                config=self._config,
                login=login,
                timeout_ms=self._timeout_ms,
            )
        except SiteLoginError as error:
            raise BomAiClientError(error.reason_code, page.url) from None
        if not signed_in:
            return
        page.goto(target_url, wait_until="domcontentloaded", timeout=self._timeout_ms)
        page.wait_for_timeout(self._settle_ms)
        if not _is_bom_ai_host(page.url):
            raise BomAiClientError("UNEXPECTED_NAVIGATION_HOST", page.url)
        _reject_bom_ai_challenge(page.locator("body").inner_text(), page.url)


class BomAiMonthCutoff(Protocol):
    def __call__(self, now: datetime) -> datetime: ...


class BomAiAdapter:
    def __init__(
        self,
        client: BomAiAuthenticatedClient,
        month_cutoff: BomAiMonthCutoff = calendar_month_cutoff,
        *,
        fx_provider: UsdRmbProvider | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._client = client
        self._month_cutoff = month_cutoff
        self._fx = fx_provider
        self._clock = clock or (lambda: datetime.now(UTC))

    def search(self, target_mpn: str, customer_quantity: int) -> SourceResult:
        del customer_quantity
        now = self._clock()
        try:
            capture = self._client.fetch_price_records(target_mpn)
            first_cutoff = self._month_cutoff(now)
        except BomAiClientError as exc:
            return self._failure(target_mpn, now, exc.code, exc.source_url)
        except (RuntimeError, TypeError, ValueError):
            return self._failure(
                target_mpn, now, "AUTHENTICATED_READ_UNAVAILABLE", None
            )

        matched = [
            record
            for record in capture.records
            if price_source_mpn_match(target_mpn, record.mpn) is not None
        ]
        valid = []
        for months in range(1, 7):
            cutoff = first_cutoff if months == 1 else calendar_month_cutoff(now, months)
            valid = [record for record in matched if cutoff <= record.observed_at <= now]
            if valid:
                break
        if not matched:
            return self._result(target_mpn, capture, SourceOutcome.NO_STRICT_MPN_MATCH)
        if not valid:
            return self._result(target_mpn, capture, SourceOutcome.NO_VALID_PRICE)

        quote: UsdRmbQuote | None = None
        if any(record.currency == "USD" for record in valid):
            try:
                if self._fx is None:
                    raise RuntimeError
                quote = self._fx.get_quote()
                if not isinstance(quote, UsdRmbQuote):
                    raise TypeError
            except (RuntimeError, TypeError, ValueError):
                return self._failure(
                    target_mpn, now, "FX_QUOTE_UNAVAILABLE", capture.url
                )

        normalized = [
            (
                record,
                record.raw_price * quote.rate
                if record.currency == "USD" and quote is not None
                else record.raw_price,
            )
            for record in valid
        ]
        selected, rmb_price = min(
            normalized,
            key=lambda item: (item[1], item[0].observed_at, item[0].mpn.casefold()),
        )
        match = price_source_mpn_match(target_mpn, selected.mpn)
        candidate = PriceCandidate(
            ResearchSource.BOM_AI,
            selected.mpn,
            selected.raw_price,
            selected.currency,
            rmb_price,
            capture.captured_at,
            capture.url,
            selected.mpn if match is MpnMatchKind.SUFFIX else None,
            age_months=months,
        )
        return self._result(
            target_mpn, capture, SourceOutcome.SUCCESS, candidate, selected.observed_at,
        )

    @staticmethod
    def _result(
        query: str,
        capture: BomAiCapture,
        outcome: SourceOutcome,
        candidate: PriceCandidate | None = None,
        selected_observed_at: datetime | None = None,
    ) -> SourceResult:
        evidence = SourceEvidence(
            ResearchSource.BOM_AI,
            query,
            candidate.matched_mpn if candidate else None,
            outcome,
            capture.captured_at,
            capture.url,
            (
                EvidenceField("records_inspected", len(capture.records)),
                EvidenceField(
                    "selected_observed_at",
                    selected_observed_at,
                ),
                EvidenceField(
                    "selected_rmb_price",
                    candidate.normalized_rmb_price if candidate else None,
                ),
            ),
        )
        return SourceResult(ResearchSource.BOM_AI, outcome, evidence, candidate)

    @staticmethod
    def _failure(
        query: str, captured_at: datetime, code: str, url: str | None
    ) -> SourceResult:
        evidence = SourceEvidence(
            ResearchSource.BOM_AI,
            query,
            None,
            SourceOutcome.SOURCE_UNAVAILABLE,
            captured_at,
            url,
            (EvidenceField("failure_code", code),),
        )
        return SourceResult(
            ResearchSource.BOM_AI, SourceOutcome.SOURCE_UNAVAILABLE, evidence
        )
