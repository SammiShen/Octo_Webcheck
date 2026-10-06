"""GSXT 首页健康检查、诊断留痕与有限恢复。"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from runners.common.output_manager import archive_output_dir
from runners.common.runner_utils import safe_filename


GSXT_HOME_URL = "https://www.gsxt.gov.cn/index.html"
GSXT_ENTRY_HOSTS = {"www.gsxt.gov.cn", "gsxt.gov.cn"}
GSXT_HOME_HOSTS = {
    "www.gsxt.gov.cn",
    "gsxt.gov.cn",
    "shiming.gsxt.gov.cn",
}
GSXT_BING_ENTRY_URL = (
    "https://www.bing.com/search?"
    "q=%E5%9B%BD%E5%AE%B6%E4%BC%81%E4%B8%9A%E4%BF%A1%E7%94%A8%E4%BF%A1%"
    "E6%81%AF%E5%85%AC%E7%A4%BA%E7%B3%BB%E7%BB%9F"
)
GSXT_BING_RESULT_TITLE = "国家企业信用信息公示系统"
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
HOME_BODY_TEXT_MIN_LENGTH = 20
HOME_BODY_HTML_MIN_LENGTH = 50
HOME_RECOVERY_WAIT_MS = 5_000


class GsxtHomeState(StrEnum):
    READY = "READY"
    PAGE_NOT_READY = "PAGE_NOT_READY"
    ENVIRONMENT_CHECK_FAILED = "ENVIRONMENT_CHECK_FAILED"
    LOGIN_REQUIRED = "LOGIN_REQUIRED"


class GsxtHomeError(RuntimeError):
    """GSXT 首页不可操作。"""

    def __init__(self, health: "GsxtHomeHealth"):
        self.health = health
        super().__init__(health.detail)


class GsxtPageNotReadyError(GsxtHomeError):
    """GSXT 首页未完成加载或关键结构缺失。"""


class GsxtEnvironmentCheckFailedError(GsxtHomeError):
    """GSXT Environment Checking 未正常放行。"""


class GsxtHomeLoginRequiredError(GsxtHomeError):
    """GSXT 当前确实处于登录或人工验证页面。"""


class GsxtUserPageSelectionError(RuntimeError):
    """无法从用户手动打开的标签页中唯一确定 GSXT 查询首页。"""


@dataclass(frozen=True)
class GsxtHomeHealth:
    state: GsxtHomeState
    final_url: str
    title: str
    ready_state: str
    body_text_length: int
    body_html_length: int
    body_html_snippet: str
    search_input_count: int
    visible_search_input_count: int
    query_control_count: int
    visible_query_control_count: int
    main_document_status: int | None
    critical_resource_failures: tuple[dict[str, Any], ...] = ()
    issues: tuple[str, ...] = ()
    detail: str = ""

    @property
    def is_ready(self) -> bool:
        return self.state is GsxtHomeState.READY

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "final_url": self.final_url,
            "title": self.title,
            "ready_state": self.ready_state,
            "body_text_length": self.body_text_length,
            "body_html_length": self.body_html_length,
            "body_html_snippet": self.body_html_snippet,
            "search_input_count": self.search_input_count,
            "visible_search_input_count": self.visible_search_input_count,
            "query_control_count": self.query_control_count,
            "visible_query_control_count": self.visible_query_control_count,
            "main_document_status": self.main_document_status,
            "critical_resource_failures": list(
                self.critical_resource_failures
            ),
            "issues": list(self.issues),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class GsxtHomeRecoveryResult:
    page: Any
    health: GsxtHomeHealth
    diagnostic_session: "GsxtHomeDiagnosticSession"
    diagnostic_zip: Path


@dataclass(frozen=True)
class GsxtUserPageAdoptionResult:
    page: Any
    health: GsxtHomeHealth
    diagnostic_session: "GsxtHomeDiagnosticSession"
    diagnostic_zip: Path


def _time_text() -> str:
    return datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S +08:00")


def _time_token() -> str:
    return datetime.now(SHANGHAI_TZ).strftime("%Y%m%d_%H%M%S_%f")


def _redact_url(raw_url: str) -> str:
    """保留诊断价值，同时遮蔽常见认证类查询参数。"""
    try:
        parsed = urlsplit(str(raw_url or ""))
        sensitive = re.compile(
            r"token|ticket|session|auth|password|passwd|secret|signature",
            re.IGNORECASE,
        )
        query = [
            (key, "[REDACTED]" if sensitive.search(key) else value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        ]
        return urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                urlencode(query),
                parsed.fragment,
            )
        )
    except Exception:
        return str(raw_url or "")


def is_verified_bing_gsxt_result(text: str, href: str) -> bool:
    """只接受标题匹配且链接直接指向 GSXT 官方域名的搜索结果。"""
    normalized_text = re.sub(r"\s+", "", str(text or ""))
    host = urlsplit(str(href or "")).hostname
    return (
        GSXT_BING_RESULT_TITLE in normalized_text
        and host in GSXT_ENTRY_HOSTS
    )


def is_gsxt_query_home_url(raw_url: str) -> bool:
    """接受公开入口及已确认的实名登录后查询首页域名。"""
    return urlsplit(str(raw_url or "")).hostname in GSXT_HOME_HOSTS


async def select_user_gsxt_home_page(context):
    """
    从专用 Edge 中接管用户当前打开的 GSXT 查询首页。

    多个候选页时只接受唯一的前台页；无法唯一确定时停止，不猜选。
    """
    pages = [
        page
        for page in context.pages
        if not page.is_closed() and is_gsxt_query_home_url(page.url)
    ]
    if not pages:
        raise GsxtUserPageSelectionError(
            "没有找到可接管的 GSXT 查询首页。请在 GSXT 专用 Edge 中手动"
            "打开并登录，最后停留在显示企业搜索框的 www.gsxt.gov.cn 或"
            " shiming.gsxt.gov.cn 查询首页。"
        )

    if len(pages) == 1:
        return pages[0]

    visible_pages = []
    for page in pages:
        try:
            visibility = await asyncio.wait_for(
                page.evaluate("() => document.visibilityState"), 10,
            )
        except Exception:
            visibility = ""
        if visibility == "visible":
            visible_pages.append(page)

    if len(visible_pages) == 1:
        return visible_pages[0]

    candidate_urls = "、".join(
        dict.fromkeys(_redact_url(page.url) for page in pages)
    )
    raise GsxtUserPageSelectionError(
        "检测到多个 GSXT 查询首页标签页，无法唯一确定你希望接管的页面。"
        "请关闭多余的 GSXT 标签页，只保留并打开一个查询首页后重试。"
        f"候选页面：{candidate_urls}"
    )


def classify_gsxt_home_snapshot(
    snapshot: dict[str, Any],
    *,
    main_document_status: int | None = None,
    diagnostic_events: list[dict[str, Any]] | None = None,
    navigation_error: str = "",
) -> GsxtHomeHealth:
    """根据确定的首页语义分类；不把空白页当登录或业务结果。"""
    events = list(diagnostic_events or [])
    title = str(snapshot.get("title") or "")
    body_text = str(snapshot.get("body_text") or "")
    body_html = str(snapshot.get("body_html") or "")
    final_url = str(snapshot.get("final_url") or "")
    ready_state = str(snapshot.get("ready_state") or "")
    input_count = int(snapshot.get("search_input_count") or 0)
    visible_input_count = int(
        snapshot.get("visible_search_input_count") or 0
    )
    control_count = int(snapshot.get("query_control_count") or 0)
    visible_control_count = int(
        snapshot.get("visible_query_control_count") or 0
    )
    environment_check = bool(snapshot.get("environment_check")) or (
        "environment checking" in title.lower()
        or "environment checking" in body_text.lower()
        or "环境检查" in body_text
        or "环境检测" in body_text
    )
    login_required = bool(snapshot.get("login_required"))
    critical_failures = tuple(
        event
        for event in events
        if event.get("event") in {"requestfailed", "http_error"}
        and event.get("resource_type") in {"document", "script"}
        and urlsplit(str(event.get("url") or "")).hostname
        in GSXT_HOME_HOSTS
    )
    issues: list[str] = []

    if environment_check:
        issues.append("ENVIRONMENT_CHECK_FAILED")
        state = GsxtHomeState.ENVIRONMENT_CHECK_FAILED
        detail = "页面停留在 Environment Checking，首页尚未正常加载。"
    else:
        parsed_host = urlsplit(final_url).hostname
        if parsed_host not in GSXT_HOME_HOSTS:
            issues.append("UNEXPECTED_FINAL_URL")
        if navigation_error:
            issues.append("NAVIGATION_FAILED")
        if main_document_status is not None and main_document_status >= 400:
            issues.append(f"MAIN_DOCUMENT_HTTP_{main_document_status}")
        if len(body_text.strip()) < HOME_BODY_TEXT_MIN_LENGTH:
            issues.append("BODY_TEXT_ALMOST_EMPTY")
        if len(body_html.strip()) < HOME_BODY_HTML_MIN_LENGTH:
            issues.append("BODY_HTML_ALMOST_EMPTY")
        if critical_failures:
            issues.append("CRITICAL_RESOURCE_FAILED")

        if issues:
            state = GsxtHomeState.PAGE_NOT_READY
            detail = "GSXT 首页未达到可操作条件：" + "、".join(issues) + "。"
        elif login_required:
            state = GsxtHomeState.LOGIN_REQUIRED
            issues.append("LOGIN_REQUIRED")
            detail = "GSXT 当前页面要求登录或完成人工验证。"
        else:
            if visible_input_count != 1:
                issues.append("HOME_SEARCH_INPUT_NOT_READY")
            if visible_control_count != 1:
                issues.append("HOME_QUERY_CONTROL_NOT_READY")
            if issues:
                state = GsxtHomeState.PAGE_NOT_READY
                detail = (
                    "GSXT 首页未达到可操作条件："
                    + "、".join(issues)
                    + "。"
                )
            else:
                state = GsxtHomeState.READY
                detail = "GSXT 首页搜索框与查询按钮均已可见。"

    return GsxtHomeHealth(
        state=state,
        final_url=final_url,
        title=title,
        ready_state=ready_state,
        body_text_length=len(body_text),
        body_html_length=len(body_html),
        body_html_snippet=body_html[:2_000],
        search_input_count=input_count,
        visible_search_input_count=visible_input_count,
        query_control_count=control_count,
        visible_query_control_count=visible_control_count,
        main_document_status=main_document_status,
        critical_resource_failures=critical_failures,
        issues=tuple(dict.fromkeys(issues)),
        detail=detail,
    )


async def inspect_gsxt_home_dom(page) -> dict[str, Any]:
    return await asyncio.wait_for(_inspect_gsxt_home_dom(page), 45)


async def _inspect_gsxt_home_dom(page) -> dict[str, Any]:
    """一次性读取首页健康指标，不依赖 networkidle。"""
    payload = await page.evaluate(
        r"""
        () => {
            const normalize = (value) => (value || "")
                .replace(/\s+/g, " ").trim();
            const visible = (element) => Boolean(element && (
                element.offsetWidth || element.offsetHeight ||
                element.getClientRects().length
            ));
            const inputs = Array.from(document.querySelectorAll("input"))
                .filter((element) => {
                    const placeholder = normalize(
                        element.getAttribute("placeholder")
                    );
                    return placeholder.includes("企业") ||
                        placeholder.includes("主体");
                });
            const visibleInputs = inputs.filter(visible);
            const controls = [];
            for (const input of visibleInputs) {
                let current = input.parentElement;
                for (let depth = 0; current && depth < 6; depth += 1) {
                    const nearby = Array.from(current.querySelectorAll(
                        "button, input[type='submit'], [role='button'], a, span"
                    )).filter((element) => {
                        if (!visible(element)) return false;
                        const text = normalize(
                            element.innerText || element.textContent
                        ).replace(/\s+/g, "");
                        const value = normalize(
                            element.getAttribute("value")
                        ).replace(/\s+/g, "");
                        return ["查询", "搜索"].includes(text) ||
                            ["查询", "搜索"].includes(value);
                    });
                    if (nearby.length) {
                        controls.push(...nearby);
                        break;
                    }
                    current = current.parentElement;
                }
            }
            const uniqueControls = Array.from(new Set(controls));
            const bodyText = document.body?.innerText || "";
            const bodyHtml = document.body?.innerHTML || "";
            const title = document.title || "";
            const combined = `${title} ${bodyText}`;
            return {
                final_url: location.href,
                title,
                ready_state: document.readyState,
                body_text: bodyText,
                body_html: bodyHtml,
                search_input_count: inputs.length,
                visible_search_input_count: visibleInputs.length,
                query_control_count: uniqueControls.length,
                visible_query_control_count: uniqueControls.filter(visible).length,
                environment_check:
                    /Environment Checking/i.test(combined) ||
                    combined.includes("环境检查") ||
                    combined.includes("环境检测"),
                login_required:
                    /\/login|\/signin/i.test(location.pathname) || [
                        "请登录后", "登录后查看", "拖动滑块",
                        "安全验证", "访问验证"
                    ].some((marker) => combined.includes(marker))
            };
        }
        """
    )
    # page.title() 单独读取并留痕，避免只依赖 evaluate 返回值。
    payload["title"] = await page.title()
    payload["final_url"] = page.url
    return payload


def _new_diagnostic_dir() -> Path:
    output_root = Path(__file__).resolve().parents[2] / "output"
    output_root.mkdir(parents=True, exist_ok=True)
    path = output_root / f"GSXT首页加载诊断_{_time_token()}"
    path.mkdir(parents=True, exist_ok=False)
    return path


@dataclass
class GsxtHomeDiagnosticSession:
    output_dir: Path = field(default_factory=_new_diagnostic_dir)
    events: list[dict[str, Any]] = field(default_factory=list)
    snapshots: list[dict[str, Any]] = field(default_factory=list)
    _attached: dict[int, tuple[Any, dict[str, Any]]] = field(
        default_factory=dict,
        init=False,
        repr=False,
    )
    _main_document_status: dict[int, int | None] = field(
        default_factory=dict,
        init=False,
        repr=False,
    )
    _last_snapshot_event_index: int = field(default=0, init=False, repr=False)

    def _append_event(self, event: str, **fields: Any) -> None:
        self.events.append(
            {
                "time": _time_text(),
                "event": event,
                **fields,
            }
        )

    def attach(self, page) -> None:
        """必须在页面导航前调用。"""
        page_key = id(page)
        if page_key in self._attached:
            return

        def is_main_gsxt_document(request, request_url: str) -> bool:
            if (
                str(getattr(request, "resource_type", "")) != "document"
                or urlsplit(request_url).hostname not in GSXT_HOME_HOSTS
            ):
                return False
            try:
                return request.frame == page.main_frame
            except Exception:
                # 测试替身或导航极早期可能暂时没有 frame；此时宁可留痕。
                return True

        def on_console(message) -> None:
            self._append_event(
                "console",
                level=str(getattr(message, "type", "")),
                text=str(getattr(message, "text", ""))[:4_000],
            )

        def on_page_error(error) -> None:
            self._append_event("pageerror", message=str(error)[:8_000])

        def on_request_failed(request) -> None:
            resource_type = str(getattr(request, "resource_type", ""))
            request_url = str(getattr(request, "url", ""))
            if is_main_gsxt_document(request, request_url):
                self._main_document_status[page_key] = None
            self._append_event(
                "requestfailed",
                method=str(getattr(request, "method", "")),
                url=_redact_url(request_url),
                resource_type=resource_type,
                failure=str(getattr(request, "failure", "") or "")[:2_000],
            )

        def on_response(response) -> None:
            try:
                status = int(getattr(response, "status", 0) or 0)
                request = getattr(response, "request", None)
                resource_type = str(
                    getattr(request, "resource_type", "")
                )
                response_url = str(getattr(response, "url", ""))
                if is_main_gsxt_document(request, response_url):
                    # 持久保存当前顶层导航的状态，避免人工复查第二次点击时
                    # 丢失刚刚发生的 4xx/5xx 留痕。
                    self._main_document_status[page_key] = status
                if status < 400:
                    return
                self._append_event(
                    "http_error",
                    status=status,
                    url=_redact_url(response_url),
                    resource_type=resource_type,
                )
            except Exception as exc:
                self._append_event(
                    "listener_error",
                    listener="response",
                    message=str(exc)[:2_000],
                )

        handlers = {
            "console": on_console,
            "pageerror": on_page_error,
            "requestfailed": on_request_failed,
            "response": on_response,
        }
        for event_name, handler in handlers.items():
            page.on(event_name, handler)
        self._attached[page_key] = (page, handlers)
        self._main_document_status.setdefault(page_key, None)

    def detach_all(self) -> None:
        for page, handlers in self._attached.values():
            for event_name, handler in handlers.items():
                try:
                    page.remove_listener(event_name, handler)
                except Exception:
                    pass
        self._attached.clear()

    def begin_navigation(self, page) -> int:
        """清空该页上次主文档状态并打开新的事件窗口。"""
        self._main_document_status[id(page)] = None
        return self.start_event_window()

    def start_event_window(self) -> int:
        return len(self.events)

    async def capture(
        self,
        page,
        label: str,
        *,
        main_document_status: int | None = None,
        navigation_error: str = "",
        event_start: int | None = None,
    ) -> GsxtHomeHealth:
        attempt_number = len(self.snapshots) + 1
        file_prefix = (
            f"{attempt_number:02d}_{safe_filename(label)}"
        )
        window_start = (
            self._last_snapshot_event_index
            if event_start is None
            else event_start
        )
        window_events = self.events[window_start:]

        try:
            snapshot = await inspect_gsxt_home_dom(page)
        except Exception as exc:
            snapshot = {
                "final_url": getattr(page, "url", ""),
                "title": "",
                "ready_state": "",
                "body_text": "",
                "body_html": "",
                "search_input_count": 0,
                "visible_search_input_count": 0,
                "query_control_count": 0,
                "visible_query_control_count": 0,
                "environment_check": False,
                "login_required": False,
            }
            navigation_error = navigation_error or (
                f"页面指标读取失败：{type(exc).__name__}: {exc}"
            )

        try:
            full_html = await asyncio.wait_for(page.content(), 10)
        except Exception as exc:
            full_html = ""
            self._append_event(
                "diagnostic_capture_error",
                artifact="html",
                message=str(exc)[:2_000],
            )
        html_path = self.output_dir / f"{file_prefix}.html"
        html_path.write_text(full_html, encoding="utf-8")

        screenshot_path = self.output_dir / f"{file_prefix}.png"
        try:
            await asyncio.wait_for(page.screenshot(path=str(screenshot_path), full_page=True), 10)
        except Exception as exc:
            self._append_event(
                "diagnostic_capture_error",
                artifact="screenshot",
                message=str(exc)[:2_000],
            )

        effective_document_status = (
            main_document_status
            if main_document_status is not None
            else self._main_document_status.get(id(page))
        )
        health = classify_gsxt_home_snapshot(
            snapshot,
            main_document_status=effective_document_status,
            diagnostic_events=window_events,
            navigation_error=navigation_error,
        )
        payload = {
            "captured_at": _time_text(),
            "label": label,
            "navigation_error": navigation_error,
            "health": health.to_dict(),
            "events_since_navigation": window_events,
            "html_file": html_path.name,
            "screenshot_file": (
                screenshot_path.name if screenshot_path.exists() else ""
            ),
        }
        json_path = self.output_dir / f"{file_prefix}.json"
        json_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.snapshots.append(payload)
        self._last_snapshot_event_index = len(self.events)
        self._write_summary()
        return health

    def _write_summary(self) -> None:
        (self.output_dir / "browser_events.json").write_text(
            json.dumps(self.events, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (self.output_dir / "summary.json").write_text(
            json.dumps(
                {
                    "generated_at": _time_text(),
                    "attempt_count": len(self.snapshots),
                    "latest_health": (
                        self.snapshots[-1]["health"]
                        if self.snapshots
                        else None
                    ),
                    "snapshots": [
                        {
                            "label": item["label"],
                            "captured_at": item["captured_at"],
                            "state": item["health"]["state"],
                            "json_file": (
                                f"{index:02d}_"
                                f"{safe_filename(item['label'])}.json"
                            ),
                        }
                        for index, item in enumerate(self.snapshots, start=1)
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def archive(self) -> Path:
        self._write_summary()
        return Path(archive_output_dir(self.output_dir))


async def _navigate_and_capture(
    page,
    session: GsxtHomeDiagnosticSession,
    label: str,
    *,
    reload_page: bool = False,
    wait_after_ms: int = 0,
) -> GsxtHomeHealth:
    session.attach(page)
    await page.bring_to_front()
    event_start = session.begin_navigation(page)
    response = None
    navigation_error = ""
    try:
        if reload_page:
            response = await page.reload(
                wait_until="domcontentloaded",
                timeout=60_000,
            )
        else:
            response = await page.goto(
                GSXT_HOME_URL,
                wait_until="domcontentloaded",
                timeout=60_000,
            )
    except Exception as exc:
        navigation_error = f"{type(exc).__name__}: {exc}"
        session._append_event(
            "navigation_error",
            operation="reload" if reload_page else "goto",
            message=navigation_error[:8_000],
        )
    if wait_after_ms:
        await page.wait_for_timeout(wait_after_ms)
    status = int(response.status) if response is not None else None
    if status is not None:
        session._main_document_status[id(page)] = status
    return await session.capture(
        page,
        label,
        main_document_status=status,
        navigation_error=navigation_error,
        event_start=event_start,
    )


async def _find_first_verified_bing_result(page):
    """按页面顺序寻找第一个可见、直达 GSXT 官方域名的结果。"""
    selectors = "li.b_algo h2 a[href], main h2 a[href], h2 a[href]"
    for _ in range(40):
        links = page.locator(selectors)
        for index in range(await links.count()):
            link = links.nth(index)
            try:
                if not await link.is_visible():
                    continue
                text = str(await link.inner_text() or "")
                href = str(await link.get_attribute("href") or "")
                if is_verified_bing_gsxt_result(text, href):
                    return link, text, href
            except Exception:
                continue
        await page.wait_for_timeout(500)
    return None, "", ""


async def _enter_gsxt_via_bing_and_capture(
    context,
    page,
    session: GsxtHomeDiagnosticSession,
    label: str,
) -> tuple[Any, GsxtHomeHealth]:
    """经 Bing 的可见官方结果进入 GSXT，不伪造或绕过环境检查。"""
    session.attach(page)
    await page.bring_to_front()
    event_start = session.begin_navigation(page)
    navigation_error = ""

    try:
        await page.goto(
            GSXT_BING_ENTRY_URL,
            wait_until="domcontentloaded",
            timeout=60_000,
        )
        link, result_text, result_href = (
            await _find_first_verified_bing_result(page)
        )
        if link is None:
            raise RuntimeError(
                "Bing 搜索页未找到标题匹配且直达 gsxt.gov.cn 的可见结果。"
            )

        session._append_event(
            "bing_entry_selected",
            result_text=re.sub(r"\s+", " ", result_text).strip()[:500],
            result_url=_redact_url(result_href),
        )

        before_pages = {id(item) for item in context.pages}

        def on_context_page(new_page) -> None:
            session.attach(new_page)

        context.on("page", on_context_page)
        try:
            await link.click(timeout=30_000)
            target_page = None
            for _ in range(120):
                possible_pages = [page] + [
                    item
                    for item in context.pages
                    if id(item) not in before_pages
                ]
                target_page = next(
                    (
                        item
                        for item in possible_pages
                        if urlsplit(str(item.url or "")).hostname
                        in GSXT_HOME_HOSTS
                    ),
                    None,
                )
                if target_page is not None:
                    break
                await page.wait_for_timeout(500)
            if target_page is None:
                raise RuntimeError(
                    "点击 Bing 官方结果后未进入 gsxt.gov.cn。"
                )
        finally:
            try:
                context.remove_listener("page", on_context_page)
            except Exception:
                pass

        page = target_page
        session.attach(page)
        await page.bring_to_front()
        try:
            await page.wait_for_load_state(
                "domcontentloaded",
                timeout=60_000,
            )
        except Exception as exc:
            session._append_event(
                "navigation_error",
                operation="bing_result_click",
                message=f"{type(exc).__name__}: {exc}"[:8_000],
            )
        await page.wait_for_timeout(HOME_RECOVERY_WAIT_MS)
    except Exception as exc:
        navigation_error = f"{type(exc).__name__}: {exc}"
        session._append_event(
            "navigation_error",
            operation="bing_entry",
            message=navigation_error[:8_000],
        )

    health = await session.capture(
        page,
        label,
        navigation_error=navigation_error,
        event_start=event_start,
    )
    return page, health


async def open_gsxt_home_with_recovery(
    context,
    page,
) -> GsxtHomeRecoveryResult:
    """初次导航＋等待＋一次 reload＋同上下文新页面，次数严格封顶。"""
    session = GsxtHomeDiagnosticSession()
    current_page = page

    def should_auto_recover(value: GsxtHomeHealth) -> bool:
        return value.state in {
            GsxtHomeState.PAGE_NOT_READY,
            GsxtHomeState.ENVIRONMENT_CHECK_FAILED,
        }

    current_page, health = await _enter_gsxt_via_bing_and_capture(
        context,
        current_page,
        session,
        "经Bing首次进入",
    )
    if should_auto_recover(health):
        event_start = session.start_event_window()
        await current_page.wait_for_timeout(HOME_RECOVERY_WAIT_MS)
        health = await session.capture(
            current_page,
            "等待5秒复查",
            main_document_status=health.main_document_status,
            event_start=event_start,
        )
    if should_auto_recover(health):
        health = await _navigate_and_capture(
            current_page,
            session,
            "普通reload一次",
            reload_page=True,
            wait_after_ms=HOME_RECOVERY_WAIT_MS,
        )
    if should_auto_recover(health):
        current_page = await context.new_page()
        # 新页面必须先挂监听，再进入 Bing 搜索结果。
        session.attach(current_page)
        current_page, health = await _enter_gsxt_via_bing_and_capture(
            context,
            current_page,
            session,
            "同上下文新页面经Bing重试",
        )

    return GsxtHomeRecoveryResult(
        page=current_page,
        health=health,
        diagnostic_session=session,
        diagnostic_zip=session.archive(),
    )


async def check_current_gsxt_home(
    page,
    session: GsxtHomeDiagnosticSession | None = None,
    *,
    label: str = "人工恢复复查",
) -> tuple[GsxtHomeHealth, GsxtHomeDiagnosticSession, Path]:
    """不替用户刷新；只重新检查用户当前已恢复的页面。"""
    selected_session = session or GsxtHomeDiagnosticSession()
    selected_session.attach(page)
    health = await selected_session.capture(page, label)
    return health, selected_session, selected_session.archive()


async def adopt_user_gsxt_home_page(
    context,
    session: GsxtHomeDiagnosticSession | None = None,
) -> GsxtUserPageAdoptionResult:
    """接管用户手动打开的页面；不执行 goto、reload 或搜索引擎跳转。"""
    selected_session = session or GsxtHomeDiagnosticSession()
    page = await select_user_gsxt_home_page(context)
    selected_session.attach(page)
    event_start = selected_session.start_event_window()
    selected_session._append_event(
        "user_page_adopted",
        url=_redact_url(page.url),
    )
    health = await selected_session.capture(
        page,
        "接管用户当前页面",
        event_start=event_start,
    )
    return GsxtUserPageAdoptionResult(
        page=page,
        health=health,
        diagnostic_session=selected_session,
        diagnostic_zip=selected_session.archive(),
    )


async def validate_gsxt_home(page) -> GsxtHomeHealth:
    """无导航的严格检查，供登录确认和批量查询入口复核。"""
    snapshot = await inspect_gsxt_home_dom(page)
    health = classify_gsxt_home_snapshot(snapshot)
    if health.state is GsxtHomeState.ENVIRONMENT_CHECK_FAILED:
        raise GsxtEnvironmentCheckFailedError(health)
    if health.state is GsxtHomeState.LOGIN_REQUIRED:
        raise GsxtHomeLoginRequiredError(health)
    if not health.is_ready:
        raise GsxtPageNotReadyError(health)
    return health
