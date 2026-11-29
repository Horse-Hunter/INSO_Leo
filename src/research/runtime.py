"""Research V1 production runtime composition.

Research owns its production runtime. This module builds the single
``ResearchService`` used by the Workflow V1 live smoke from an explicit,
Git-ignored, non-secret local configuration file (default
``runtime/research.json``), and it reports observable, fail-closed readiness for
every prerequisite:

    * canonical Core credential site availability, reported by ``site_id``
      only and never by value,
    * the loopback CDP endpoint used by the authenticated, read-only source
      sessions and the optional IC.net CDP acquisition path,
    * presence and validity of the runtime configuration itself.

The configuration file must never contain a secret. Credentials are retrieved
only through ``src.core`` (see :mod:`src.research.credentials`).

Configuration schema (all values non-secret)::

    {
      "excel_output_path": "data/调研价格.xlsx",
      "browser": {"channel": "chrome", "headless": false,
                  "timeout_ms": 45000, "settle_ms": 3000},
      "cdp": {"cdp_url": "http://127.0.0.1:9222"},
      "icnet": {"mode": "credentials"},
      "bom_ai": {
        "login_url": "https://<bom.ai login page>",
        "result_url_template": "https://<bom.ai model page>/{mpn}",
        "username_selector": "...",
        "password_selector": "...",
        "login_button_selector": "...",
        "company_selector": null,
        "post_login_ready_selector": null
      },
      "inso": {
        "login_url": "https://<inso login page>",
        "cdp_url": "http://127.0.0.1:9222",
        "pagesize": 30
      }
    }

``excel_output_path``, ``bom_ai``, and ``inso`` are required; ``browser``,
``cdp``, and ``icnet`` fall back to defaults. ``icnet.mode`` is
``credentials`` (Core Provider login in a fresh browser) or ``cdp`` (read
through the Owner-authorized ordinary Chrome session on ``cdp.cdp_url``).
INSO is read through the same Owner-authorised CDP session on
``inso.cdp_url`` (falls back to ``cdp.cdp_url``); Stock_VenQuote history is
the only approved read surface.
"""

from __future__ import annotations

import argparse
import json
import socket
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from src.core import CredentialProvider
from src.core.app_paths import runtime_config_path
from src.inso.session import InsoOperationAccess

from .bom_ai import (
    BomAiAdapter,
    BomAiAuthenticatedBrowser,
    BomAiBrowserConfig,
    BomAiCredentialedClient,
    CdpBomAiAuthenticatedBrowser,
)
from .cdp_pages import connect_cdp, shared_playwright_factory
from .credentials import (
    RESEARCH_CREDENTIAL_SITE_IDS,
    CoreResearchCredentials,
    CredentialReadiness,
)
from .ecb_fx import EcbDailyUsdRmbProvider
from .excel_output import ResearchExcelOutput
from .findchips import CdpFindchipsClient, FindchipsAdapter, FindchipsPageClient
from .fx import UsdRmbProvider
from .hqew import CdpHqewClient, HqewAdapter, HqewPageClient
from .icnet import (
    CdpIcNetClient,
    IcNetAdapter,
    IcNetPageClient,
    PlaywrightIcNetClient,
)
from .inso_history import (
    InsoBrowserConfig,
    InsoCredentialedClient,
    InsoHistoryAdapter,
    InsoReadOnlyBrowser,
    PlaywrightInsoReadOnlyBrowser,
)
from .lcsc import CdpLcscClient, LcscAdapter, LcscPageClient
from .service import ResearchService

DEFAULT_RUNTIME_CONFIG_RELATIVE_PATH = Path("runtime") / "research.json"


class ResearchRuntimeError(RuntimeError):
    """Base class for Research runtime composition failures."""


class ResearchRuntimeConfigError(ResearchRuntimeError):
    """The Git-ignored runtime configuration is missing or invalid."""


class ResearchRuntimePrerequisiteError(ResearchRuntimeError):
    """A required runtime prerequisite is unavailable, so Research fails closed."""


@dataclass(frozen=True, slots=True)
class BrowserRuntimeConfig:
    """Shared Playwright options for every Research browser acquisition."""

    channel: str = "chrome"
    headless: bool = False
    timeout_ms: int = 45_000
    settle_ms: int = 3_000

    def __post_init__(self) -> None:
        if not isinstance(self.channel, str):
            raise TypeError("browser channel must be a string")
        if not self.channel.strip():
            raise ValueError("browser channel must not be blank")
        if not isinstance(self.headless, bool):
            raise TypeError("browser headless must be a boolean")
        for name, value in (
            ("timeout_ms", self.timeout_ms),
            ("settle_ms", self.settle_ms),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"browser {name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class CdpRuntimeConfig:
    """Loopback CDP endpoint of the Owner-authorized ordinary Chrome session."""

    cdp_url: str = "http://127.0.0.1:9222"

    def __post_init__(self) -> None:
        try:
            parsed = urlsplit(self.cdp_url)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("cdp_url must be a valid loopback URL") from exc
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.hostname is None
            or not _is_loopback_hostname(parsed.hostname)
        ):
            raise ValueError("cdp_url must be a loopback http(s) URL")
        if port is None:
            raise ValueError("cdp_url must include an explicit port")


@dataclass(frozen=True, slots=True)
class IcNetRuntimeConfig:
    """IC.net acquisition path selector.

    ``credentials`` logs in with the Core Provider login in a freshly launched
    browser. ``cdp`` reads through the Owner-authorized ordinary Chrome session,
    which is required when IC.net serves an empty stub to a newly launched
    browser. Neither mode bypasses a login, challenge, or security check.
    """

    mode: str = "credentials"

    def __post_init__(self) -> None:
        if self.mode not in {"credentials", "cdp"}:
            raise ValueError("icnet mode must be 'credentials' or 'cdp'")


@dataclass(frozen=True, slots=True)
class ResearchRuntimeConfig:
    """Validated non-secret runtime configuration for the Research service."""

    excel_output_path: Path
    bom_ai: BomAiBrowserConfig
    inso: InsoBrowserConfig
    browser: BrowserRuntimeConfig = field(default_factory=BrowserRuntimeConfig)
    cdp: CdpRuntimeConfig = field(default_factory=CdpRuntimeConfig)
    icnet: IcNetRuntimeConfig = field(default_factory=IcNetRuntimeConfig)

    def __post_init__(self) -> None:
        if not isinstance(self.excel_output_path, Path):
            raise TypeError("excel_output_path must be a pathlib.Path")
        if not self.excel_output_path.name:
            raise ValueError("excel_output_path must name a workbook file")


@dataclass(frozen=True, slots=True)
class ResearchRuntimeReadiness:
    """Observable, non-secret readiness for the Research production runtime."""

    credentials: tuple[CredentialReadiness, ...]
    cdp_url: str
    cdp_reachable: bool

    @property
    def missing_site_ids(self) -> tuple[str, ...]:
        return tuple(
            item.site_id for item in self.credentials if not item.available
        )

    @property
    def ready(self) -> bool:
        return not self.missing_site_ids and self.cdp_reachable

    def issues(self) -> tuple[str, ...]:
        """Return non-secret readiness problems in canonical source order."""

        problems = [
            f"credential site not ready: {item.site_id} ({item.reason})"
            for item in self.credentials
            if not item.available
        ]
        if not self.cdp_reachable:
            problems.append(
                f"authenticated CDP endpoint not reachable: {self.cdp_url}"
            )
        return tuple(problems)

    def manual_action(self) -> str | None:
        """Return the single Owner action required, or ``None`` when ready."""

        actions: list[str] = []
        if self.missing_site_ids:
            actions.append(
                "在 Vault Manager 中补配置 Site ID: "
                + ", ".join(self.missing_site_ids)
            )
        if not self.cdp_reachable:
            actions.append(
                f"启动已授权的本地 Chrome 并开放 CDP: {self.cdp_url}"
            )
        return "；".join(actions) if actions else None


def _is_loopback_hostname(hostname: str) -> bool:
    if hostname.casefold() == "localhost":
        return True
    try:
        return ip_address(hostname).is_loopback
    except ValueError:
        return False


def default_runtime_config_path() -> Path:
    """Return the default Git-ignored runtime configuration path."""

    return runtime_config_path("research.json")


def load_runtime_config(path: str | Path | None = None) -> ResearchRuntimeConfig:
    """Read and validate the non-secret runtime configuration.

    Raises :class:`ResearchRuntimeConfigError` when the file is missing, is not
    JSON, or omits/invalidates a required non-secret setting.
    """

    config_path = Path(path) if path is not None else default_runtime_config_path()
    if not config_path.is_file():
        raise ResearchRuntimeConfigError(
            f"runtime configuration file not found: {config_path}"
        )
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ResearchRuntimeConfigError(
            f"runtime configuration is not readable JSON: {config_path}"
        ) from exc
    if not isinstance(raw, Mapping):
        raise ResearchRuntimeConfigError(
            "runtime configuration root must be a JSON object"
        )
    return _config_from_mapping(raw)


def assess_readiness(
    cdp_url: str,
    *,
    provider: CredentialProvider | None = None,
    cdp_probe: Callable[[str], bool] | None = None,
) -> ResearchRuntimeReadiness:
    """Report credential and CDP readiness without exposing credential values.

    ``cdp_url`` is the only runtime input required, so readiness for the
    credential and HQEW prerequisites can be checked before the DOM-level
    runtime configuration exists.
    """

    credentials = CoreResearchCredentials(provider)
    probe = cdp_probe or probe_loopback_endpoint
    return ResearchRuntimeReadiness(
        credentials=tuple(
            credentials.check(site_id)
            for site_id in RESEARCH_CREDENTIAL_SITE_IDS
        ),
        cdp_url=cdp_url,
        cdp_reachable=probe(cdp_url),
    )


def require_ready(readiness: ResearchRuntimeReadiness) -> None:
    """Fail closed with an observable error when a prerequisite is missing."""

    if not readiness.ready:
        raise ResearchRuntimePrerequisiteError("; ".join(readiness.issues()))


def probe_loopback_endpoint(url: str, *, timeout: float = 1.0) -> bool:
    """Return whether a loopback TCP endpoint accepts a connection."""

    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("endpoint must be a valid loopback URL") from exc
    host = parsed.hostname
    if host is None or not _is_loopback_hostname(host):
        raise ValueError("only loopback endpoints may be probed")
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def build_icnet_client(
    config: ResearchRuntimeConfig,
    credentials: CoreResearchCredentials,
    *,
    icnet_client: IcNetPageClient | None = None,
    playwright_factory: Callable[[], object] | None = None,
) -> IcNetPageClient:
    """Select the configured IC.net acquisition path."""

    if icnet_client is not None:
        return icnet_client
    browser = config.browser
    if config.icnet.mode == "cdp":
        return CdpIcNetClient(
            cdp_url=config.cdp.cdp_url,
            timeout_ms=browser.timeout_ms,
            settle_ms=browser.settle_ms,
            login_provider=credentials.icnet,
            playwright_factory=playwright_factory,
        )
    return PlaywrightIcNetClient(
        credentials.icnet,
        timeout_ms=browser.timeout_ms,
        headless=browser.headless,
        channel=browser.channel,
    )


def build_research_service(
    config: ResearchRuntimeConfig,
    *,
    provider: CredentialProvider | None = None,
    fx_provider: UsdRmbProvider | None = None,
    clock: Callable[[], datetime] | None = None,
    icnet_client: IcNetPageClient | None = None,
    findchips_client: FindchipsPageClient | None = None,
    hqew_client: HqewPageClient | None = None,
    lcsc_client: LcscPageClient | None = None,
    bom_ai_browser: BomAiAuthenticatedBrowser | None = None,
    inso_browser: InsoReadOnlyBrowser | None = None,
    inso_operation_access: InsoOperationAccess | Callable[[], InsoOperationAccess] | None = None,
    playwright_provider: Callable[[], tuple[object, object] | None] | None = None,
    page_admission=None,
    source_observer: Callable | None = None,
    inso_query: Callable | None = None,
    source_query: Callable | None = None,
) -> ResearchService:
    """Compose the canonical ``ResearchService`` from validated runtime config.

    Every acquisition boundary is injectable so deterministic tests can prove
    that all canonical sources are wired without touching the network. Missing
    per-source prerequisites still surface as observable fail-closed results at
    execution time.

    ``playwright_provider`` lets the launcher hand the already-attached CDP
    ``(playwright, browser)`` pair to every browser-backed source. Playwright's
    synchronous API cannot be started twice in one thread, so without it the
    sources would each try to open a second connection and fail; with it they
    reuse the single protected session. Outside the launcher it is ``None`` and
    each source keeps its own connection.
    """

    credentials = CoreResearchCredentials(provider)
    fx = fx_provider or EcbDailyUsdRmbProvider()
    browser = config.browser
    playwright_factory = (
        shared_playwright_factory(playwright_provider, admission=page_admission)
        if playwright_provider is not None or page_admission is not None
        else None
    )

    icnet_client = build_icnet_client(
        config,
        credentials,
        icnet_client=icnet_client,
        playwright_factory=playwright_factory,
    )
    findchips_client = findchips_client or CdpFindchipsClient(
        cdp_url=config.cdp.cdp_url,
        timeout_ms=browser.timeout_ms,
        login_provider=credentials.findchips,
        playwright_factory=playwright_factory,
    )
    hqew_client = hqew_client or CdpHqewClient(
        cdp_url=config.cdp.cdp_url,
        timeout_ms=browser.timeout_ms,
        settle_ms=browser.settle_ms,
        login_provider=credentials.hqew,
        playwright_factory=playwright_factory,
    )
    lcsc_client = lcsc_client or CdpLcscClient(
        cdp_url=config.cdp.cdp_url,
        timeout_ms=browser.timeout_ms,
        login_provider=credentials.lcsc,
        playwright_factory=playwright_factory,
    )
    bom_ai_browser = bom_ai_browser or CdpBomAiAuthenticatedBrowser(
        config.bom_ai,
        cdp_url=config.cdp.cdp_url,
        timeout_ms=browser.timeout_ms,
        playwright_factory=playwright_factory,
    )
    inso_browser = inso_browser or PlaywrightInsoReadOnlyBrowser(
        config.inso,
        timeout_ms=browser.timeout_ms,
        settle_ms=browser.settle_ms,
        operation_access=inso_operation_access,
    )

    return ResearchService(
        icnet=IcNetAdapter(icnet_client, clock=clock),
        findchips=FindchipsAdapter(findchips_client, fx, clock=clock),
        hqew=HqewAdapter(hqew_client, clock=clock),
        lcsc=LcscAdapter(lcsc_client, fx, clock=clock),
        bom_ai=BomAiAdapter(
            BomAiCredentialedClient(credentials.bom_ai, bom_ai_browser),
            fx_provider=fx,
            clock=clock,
        ),
        inso=InsoHistoryAdapter(
            InsoCredentialedClient(credentials.inso, inso_browser),
            fx,
            clock=clock,
        ),
        output=ResearchExcelOutput(config.excel_output_path),
        source_observer=source_observer,
        inso_query=inso_query,
        source_query=source_query,
        fx_provider=fx,
    )


def build_production_research_service(
    config: ResearchRuntimeConfig | None = None,
    *,
    config_path: str | Path | None = None,
    provider: CredentialProvider | None = None,
    cdp_probe: Callable[[str], bool] | None = None,
    playwright_provider: Callable[[], tuple[object, object] | None] | None = None,
) -> ResearchService:
    """Load config, verify every prerequisite, then compose; fail closed."""

    resolved = config if config is not None else load_runtime_config(config_path)
    require_ready(
        assess_readiness(
            resolved.cdp.cdp_url, provider=provider, cdp_probe=cdp_probe
        )
    )
    return build_research_service(
        resolved, provider=provider, playwright_provider=playwright_provider
    )


def format_readiness(readiness: ResearchRuntimeReadiness) -> str:
    """Render a non-secret readiness report for Owner/ops use."""

    lines = ["Research runtime readiness"]
    for item in readiness.credentials:
        state = "READY" if item.available else f"NOT READY ({item.reason})"
        lines.append(f"  credential {item.site_id}: {state}")
    cdp_state = "READY" if readiness.cdp_reachable else "NOT REACHABLE"
    lines.append(f"  authorized cdp {readiness.cdp_url}: {cdp_state}")
    lines.append(f"runtime readiness: {'READY' if readiness.ready else 'BLOCKED'}")
    action = readiness.manual_action()
    if action:
        lines.append(f"manual action: {action}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the read-only Research runtime readiness check as a CLI."""

    parser = argparse.ArgumentParser(
        description="Research V1 read-only runtime readiness check"
    )
    parser.add_argument(
        "--config",
        default=None,
        help=(
            "path to the Git-ignored non-secret runtime configuration JSON "
            f"(default: {DEFAULT_RUNTIME_CONFIG_RELATIVE_PATH})"
        ),
    )
    args = parser.parse_args(argv)
    try:
        config = load_runtime_config(args.config)
    except ResearchRuntimeConfigError as exc:
        print(f"runtime config error: {exc}")
        return 2
    readiness = assess_readiness(config.cdp.cdp_url)
    print(format_readiness(readiness))
    return 0 if readiness.ready else 1


def _config_from_mapping(raw: Mapping) -> ResearchRuntimeConfig:
    browser_section = _optional_mapping(raw, "browser")
    cdp_section = _optional_mapping(raw, "cdp")
    icnet_section = _optional_mapping(raw, "icnet")
    bom_ai_section = _require_mapping(raw, "bom_ai")
    inso_section = _require_mapping(raw, "inso")

    inso_kwargs: dict = {
        "login_url": _require_text(inso_section, "login_url", prefix="inso"),
        "cdp_url": _optional_text(inso_section, "cdp_url")
        or CdpRuntimeConfig().cdp_url,
        "pagesize": _optional_int(inso_section, "pagesize", default=30),
    }

    try:
        return ResearchRuntimeConfig(
            excel_output_path=Path(
                _require_text(raw, "excel_output_path")
            ),
            bom_ai=BomAiBrowserConfig(
                login_url=_require_text(
                    bom_ai_section, "login_url", prefix="bom_ai"
                ),
                result_url_template=_require_text(
                    bom_ai_section, "result_url_template", prefix="bom_ai"
                ),
                username_selector=_require_text(
                    bom_ai_section, "username_selector", prefix="bom_ai"
                ),
                password_selector=_require_text(
                    bom_ai_section, "password_selector", prefix="bom_ai"
                ),
                login_button_selector=_require_text(
                    bom_ai_section, "login_button_selector", prefix="bom_ai"
                ),
                company_selector=_optional_text(
                    bom_ai_section, "company_selector"
                ),
                post_login_ready_selector=_optional_text(
                    bom_ai_section, "post_login_ready_selector"
                ),
            ),
            inso=InsoBrowserConfig(**inso_kwargs),
            browser=BrowserRuntimeConfig(
                channel=_optional_text(browser_section, "channel") or "chrome",
                headless=_optional_bool(
                    browser_section, "headless", default=False
                ),
                timeout_ms=_optional_int(
                    browser_section, "timeout_ms", default=45_000
                ),
                settle_ms=_optional_int(
                    browser_section, "settle_ms", default=3_000
                ),
            ),
            cdp=CdpRuntimeConfig(
                cdp_url=_optional_text(cdp_section, "cdp_url")
                or CdpRuntimeConfig().cdp_url
            ),
            icnet=IcNetRuntimeConfig(
                mode=_optional_text(icnet_section, "mode") or "credentials"
            ),
        )
    except (TypeError, ValueError) as exc:
        raise ResearchRuntimeConfigError(
            "runtime configuration value is invalid"
        ) from exc


def _require_mapping(raw: Mapping, key: str) -> Mapping:
    value = raw.get(key)
    if not isinstance(value, Mapping):
        raise ResearchRuntimeConfigError(
            f"runtime configuration requires a JSON object at '{key}'"
        )
    return value


def _optional_mapping(raw: Mapping, key: str) -> Mapping:
    value = raw.get(key)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ResearchRuntimeConfigError(
            f"runtime configuration '{key}' must be a JSON object"
        )
    return value


def _require_text(raw: Mapping, key: str, *, prefix: str | None = None) -> str:
    value = raw.get(key)
    label = f"{prefix}.{key}" if prefix else key
    if not isinstance(value, str) or not value.strip():
        raise ResearchRuntimeConfigError(
            f"runtime configuration requires a non-empty string at '{label}'"
        )
    return value


def _optional_text(raw: Mapping, key: str, *, prefix: str | None = None) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    label = f"{prefix}.{key}" if prefix else key
    if not isinstance(value, str) or not value.strip():
        raise ResearchRuntimeConfigError(
            f"runtime configuration '{label}' must be a non-empty string"
        )
    return value


def _optional_bool(raw: Mapping, key: str, *, default: bool) -> bool:
    value = raw.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ResearchRuntimeConfigError(
            f"runtime configuration '{key}' must be a boolean"
        )
    return value


def _optional_int(raw: Mapping, key: str, *, default: int) -> int:
    value = raw.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ResearchRuntimeConfigError(
            f"runtime configuration '{key}' must be an integer"
        )
    return value


def _optional_text_sequence(raw: Mapping, key: str) -> tuple[str, ...] | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise ResearchRuntimeConfigError(
            f"runtime configuration '{key}' must be a non-empty list"
        )
    if any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ResearchRuntimeConfigError(
            f"runtime configuration '{key}' must contain non-empty strings"
        )
    return tuple(value)


if __name__ == "__main__":  # pragma: no cover - manual readiness entry point
    raise SystemExit(main())


class MarketReadOwnerRequired(RuntimeError):
    """This source/auth transition must remain on the original browser owner."""

    reason = "MARKET_OWNER_REQUIRED"


class ResearchMarketSession:
    """One thread-local attached client, assembled from canonical source clients.

    Lifecycle is owned by Launcher. No credentials are resolved or login submitted
    here. BOM and INSO keep their existing owner-side protected/authenticated path.
    This optional interface is not connected to production module execution yet.
    """

    def __init__(self, config, admission):
        import threading

        from .cdp_pages import PageResourceAdmission
        if (type(config) is not ResearchRuntimeConfig or config.cdp.cdp_url.rstrip('/') != 'http://127.0.0.1:9222'
                or config.icnet.mode != 'cdp' or not isinstance(admission, PageResourceAdmission)):
            raise ValueError("MARKET_SESSION_CONFIG_INVALID")
        self._config, self._admission = config, admission
        self._thread = threading.get_ident()
        self._playwright = self._browser = self._service = None

    def _check_thread(self):
        import threading
        if threading.get_ident() != self._thread:
            from .cdp_pages import PageTargetOwnershipError
            fault = PageTargetOwnershipError((RuntimeError("MARKET_SESSION_THREAD_MISMATCH"),))
            self._admission.invalidate(fault)
            raise fault

    def __enter__(self):
        from playwright.sync_api import sync_playwright

        from .cdp_pages import bind_page_admission
        self._check_thread()
        self._admission.require_open()
        if self._playwright is not None:
            raise RuntimeError("MARKET_SESSION_ALREADY_OPEN")
        self._playwright = sync_playwright().start()
        try:
            self._browser = connect_cdp(
                self._playwright.chromium, self._config.cdp.cdp_url,
                timeout=self._config.browser.timeout_ms,
            )
            bind_page_admission(self._browser, self._admission)
            if not self._browser.is_connected() or len(self._browser.contexts) != 1:
                raise RuntimeError("MARKET_CDP_CONTEXT_INVALID")
            # These providers capture only this actor's client, on this thread.
            # None of the clients below can submit a login form.
            factory = shared_playwright_factory(lambda: (self._playwright, self._browser),
                                                 admission=self._admission)
            common = {"cdp_url": self._config.cdp.cdp_url,
                      "timeout_ms": self._config.browser.timeout_ms, "playwright_factory": factory}
            self._service = build_research_service(self._config,
                icnet_client=CdpIcNetClient(**common, login_provider=None),
                findchips_client=CdpFindchipsClient(**common, login_provider=None),
                hqew_client=CdpHqewClient(**common, login_provider=None, navigate=True),
                lcsc_client=CdpLcscClient(**common, login_provider=None),
                playwright_provider=lambda: (self._playwright, self._browser),
                page_admission=self._admission)
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def shared_provider(self):
        """Borrow this thread-owned attachment; never start another browser/client."""
        self._check_thread()
        self._admission.require_open()
        if self._playwright is None or self._browser is None:
            raise RuntimeError("MARKET_SESSION_NOT_OPEN")
        return self._playwright, self._browser

    def read(self, query):
        from uuid import uuid4

        from .cdp_pages import market_read_pages
        from .source_contracts import ResearchSource
        self._check_thread()
        self._admission.require_open()
        if self._service is None:
            raise RuntimeError("MARKET_SESSION_NOT_OPEN")
        if query.source in {ResearchSource.BOM_AI, ResearchSource.INSO}:
            raise MarketReadOwnerRequired()
        with market_read_pages('market-' + uuid4().hex, self._admission):
            result = self._service.read_market_source(query)
        self._admission.require_open()  # Adapters may translate a teardown fault.
        return result

    def __exit__(self, *_exc):
        self._check_thread()
        playwright, self._playwright = self._playwright, None
        self._browser = self._service = None
        if playwright is not None:
            playwright.stop()  # Detach this actor's client only. Never browser.close.
        return False
