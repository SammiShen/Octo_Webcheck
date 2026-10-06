"""国家企业信用信息公示系统—行政处罚信息查询。"""

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import random
import re
import time
import unicodedata
from typing import Any
from zoneinfo import ZoneInfo

from runners.common.output_manager import (
    archive_output_dir,
    create_batch_output_dir,
    write_records_to_excel,
    write_results_to_json,
)
from runners.common.result_model import CheckStatus, SearchRecord
from runners.common.runner_utils import (
    company_screenshot_filename,
    parse_keywords,
    safe_filename,
)
from runners.common.screenshot_manager import add_evidence_header
from runners.enterprise.gsxt_batch_state import GsxtBatchState
from runners.enterprise.gsxt_home_health import (
    GsxtEnvironmentCheckFailedError,
    GsxtHomeLoginRequiredError,
    GsxtPageNotReadyError,
    is_gsxt_query_home_url,
    validate_gsxt_home,
)


GSXT_URL = "https://www.gsxt.gov.cn/index.html"
GSXT_SITE_NAME = "国家企业信用信息公示系统"
GSXT_OUTPUT_NAME = "国家企业信用信息公示系统"
GSXT_CHECK_TYPE = "gsxt.administrative_penalty"
GSXT_QUERY_ITEM = "国家企业信用信息公示系统—行政处罚信息查询"
GSXT_PENALTY_LABEL = "行政处罚信息"
GSXT_REQUIRED_DETAIL_SECTION_LABELS = (
    GSXT_PENALTY_LABEL,
    "列入经营异常名录信息",
    "列入严重违法失信名单（黑名单）信息",
)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

STATE_TIMEOUT_MS = 45_000
STATE_POLL_MS = 500
STATE_STABLE_POLLS = 3
CAPTCHA_WAIT_TIMEOUT_MS = 300_000
COMPANY_TIMEOUT_SECONDS = 600
DIAGNOSTIC_TIMEOUT_SECONDS = 10
# 两家企业之间的随机停顿（秒）：尽量短，只为不让官网把连续查询判为高频访问。
COMPANY_PAUSE_SECONDS = (5, 10)
# 官网拒绝查询（空白页或 HTTP 4xx/5xx）后，冷却一段时间再自动重试当前企业。
SEARCH_REJECTED_COOLDOWN_SECONDS = 120
SEARCH_REJECTED_RETRIES = 1
# 结果页持续空白多少次轮询（每次 0.5 秒）即视为官网拒绝。
SEARCH_BLANK_POLLS = 6


class GsxtError(RuntimeError):
    """GSXT 模块基础异常。"""


class GsxtPageStructureError(GsxtError):
    """页面结构无法按已确认业务含义识别。"""


class GsxtPageLoadTimeout(GsxtError):
    """页面加载或读取超时，可以恢复首页后继续当前企业。"""


class GsxtDetailNotReady(GsxtPageStructureError):
    """详情内容或栏目入口尚未加载。"""


class GsxtSearchRejectedError(GsxtError):
    """官网拒绝了本次企业查询（结果页空白或返回 HTTP 4xx/5xx），可冷却后重试。"""


async def _evaluate(page, *args):
    # Playwright 的 evaluate 没有 timeout 参数；渲染进程卡住时也必须归还控制权。
    deadline = time.monotonic() + STATE_TIMEOUT_MS / 1000
    while True:
        try:
            return await asyncio.wait_for(page.evaluate(*args), max(.001, deadline - time.monotonic()))
        except TimeoutError as exc:
            raise GsxtPageLoadTimeout("页面读取超时，已暂停；恢复查询首页后点击「继续」。") from exc
        except Exception as exc:
            if not _is_transient_navigation_error(exc):
                raise
            if re.search(r"/(?:[^/?]*login|[^/?]*signin)", str(getattr(page, "url", "")), re.I):
                raise GsxtLoginRequiredError("官网已跳转至登录页，当前企业进度已保留；重新登录并恢复首页后点击「继续」。") from exc
            if time.monotonic() >= deadline:
                raise GsxtPageLoadTimeout("页面持续跳转未完成，请恢复首页后继续。") from exc
            await asyncio.sleep(STATE_POLL_MS / 1000)


class GsxtLoginRequiredError(GsxtError):
    """登录或人工验证状态失效。"""


class GsxtPaginationIncompleteError(GsxtError):
    """发现处罚记录，但分页证据未完整保存。"""


class GsxtManualVerificationError(GsxtError):
    """查询被验证码阻断，且人工验证未在限定时间内完成。"""

    def __init__(self, issue: str, detail: str):
        self.issue = issue
        super().__init__(detail)


def classify_gsxt_failure(
    exc: Exception,
) -> tuple[CheckStatus, str, bool]:
    """将技术/人工异常映射为标准结果；首页异常永远不是 NO_HIT。"""
    if isinstance(exc, GsxtSearchRejectedError):
        return CheckStatus.QUERY_FAILED, "SEARCH_REJECTED", True
    if isinstance(exc, (GsxtPageLoadTimeout, TimeoutError)) or type(exc).__name__ == "TimeoutError":
        return CheckStatus.QUERY_FAILED, "PAGE_LOAD_TIMEOUT", True
    if type(exc).__name__ == "TargetClosedError" or "has been closed" in str(exc):
        return CheckStatus.QUERY_FAILED, "BROWSER_DISCONNECTED", True
    if isinstance(exc, GsxtManualVerificationError):
        return CheckStatus.PENDING_MANUAL_REVIEW, exc.issue, True
    if isinstance(exc, (GsxtLoginRequiredError, GsxtHomeLoginRequiredError)):
        return CheckStatus.PENDING_MANUAL_REVIEW, "LOGIN_REQUIRED", True
    if isinstance(exc, GsxtEnvironmentCheckFailedError):
        return (
            CheckStatus.PENDING_MANUAL_REVIEW,
            "ENVIRONMENT_CHECK_FAILED",
            True,
        )
    if isinstance(exc, GsxtPageNotReadyError):
        return CheckStatus.QUERY_FAILED, "PAGE_NOT_READY", True
    if isinstance(exc, GsxtPaginationIncompleteError):
        return (
            CheckStatus.PENDING_MANUAL_REVIEW,
            "PAGINATION_INCOMPLETE",
            False,
        )
    if isinstance(exc, GsxtPageStructureError):
        return (
            CheckStatus.PENDING_MANUAL_REVIEW,
            "PAGE_STRUCTURE_CHANGED",
            True,
        )
    return CheckStatus.QUERY_FAILED, "QUERY_EXECUTION_FAILED", True


@dataclass(frozen=True)
class QueryMoment:
    display: str
    file_token: str

    @classmethod
    def now(cls) -> "QueryMoment":
        moment = datetime.now(SHANGHAI_TZ)
        return cls(
            display=moment.strftime("%Y-%m-%d %H:%M:%S +08:00"),
            file_token=moment.strftime("%Y%m%d_%H%M%S"),
        )


@dataclass(frozen=True)
class SubjectCandidate:
    name: str
    credit_code: str
    href: str = ""


@dataclass(frozen=True)
class PenaltyOutcome:
    status: CheckStatus
    result_count: int | None
    total_pages: int | None
    issues: tuple[str, ...] = ()
    detail: str = ""


def normalize_subject_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", "", normalized).strip()


def normalize_control_label(value: str) -> str:
    """统一普通空格、换行和 HTML NBSP，供按钮语义匹配使用。"""
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", "", normalized).strip()


def normalize_credit_code(value: str) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def is_credit_code(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9A-HJ-NPQRTUWXY]{18}", value))


def resolve_subject_candidate(
    expected_name: str,
    candidates: list[dict[str, Any]],
) -> tuple[SubjectCandidate | None, tuple[str, ...], str]:
    """只允许唯一的完整名称＋信用代码候选主体。"""
    expected = normalize_subject_name(expected_name)
    unique: dict[tuple[str, str], SubjectCandidate] = {}

    for raw in candidates:
        name = str(raw.get("name") or "").strip()
        code = normalize_credit_code(raw.get("credit_code") or "")
        href = str(raw.get("href") or "").strip()
        if normalize_subject_name(name) != expected:
            continue
        if not is_credit_code(code):
            continue
        key = (normalize_subject_name(name), code)
        candidate = SubjectCandidate(
            name=name,
            credit_code=code,
            href=href,
        )
        existing = unique.get(key)
        if existing is None or (not existing.href and candidate.href):
            unique[key] = candidate

    exact = list(unique.values())
    if len(exact) == 1:
        return exact[0], (), "已找到唯一完整名称及统一社会信用代码。"
    if len(exact) > 1:
        return (
            None,
            ("ENTITY_AMBIGUOUS",),
            "出现多个完整同名但统一社会信用代码不同的主体，未自动选择。",
        )
    return (
        None,
        ("ENTITY_NOT_FOUND_OR_NOT_EXACT",),
        "未找到可同时核对完整名称和统一社会信用代码的唯一主体。",
    )


def classify_penalty_state(state: dict[str, Any]) -> PenaltyOutcome | None:
    """只有行政处罚板块明确稳定时才返回业务状态。"""
    if state.get("login_required"):
        return PenaltyOutcome(
            CheckStatus.PENDING_MANUAL_REVIEW,
            None,
            None,
            ("LOGIN_REQUIRED",),
            "页面要求重新登录或完成人工验证。",
        )
    if not state.get("structure_ok"):
        return PenaltyOutcome(
            CheckStatus.QUERY_FAILED,
            None,
            None,
            ("PAGE_STRUCTURE_CHANGED",),
            "未能可靠识别行政处罚板块结构。",
        )
    if state.get("loading"):
        # 表格仍显示“正在加载”时，占位内容不能作为判定依据。
        return None

    result_count = state.get("result_count")
    total_pages = state.get("total_pages")
    row_count = int(state.get("row_count") or 0)
    explicit_no_hit = bool(state.get("explicit_no_hit"))

    if result_count == 0 and row_count == 0 and explicit_no_hit:
        return PenaltyOutcome(
            CheckStatus.NO_HIT,
            0,
            0,
            detail="行政处罚板块明确显示记录总数为 0。",
        )

    if isinstance(result_count, int) and result_count > 0 and row_count > 0:
        if not isinstance(total_pages, int) or total_pages < 1:
            return PenaltyOutcome(
                CheckStatus.PENDING_MANUAL_REVIEW,
                result_count,
                None,
                ("PAGINATION_UNCERTAIN",),
                "已发现处罚记录，但无法可靠确定总页数。",
            )
        return PenaltyOutcome(
            CheckStatus.HIT,
            result_count,
            total_pages,
            detail="行政处罚板块存在处罚记录。",
        )

    if row_count > 0 and not isinstance(result_count, int):
        return PenaltyOutcome(
            CheckStatus.PENDING_MANUAL_REVIEW,
            None,
            total_pages if isinstance(total_pages, int) else None,
            ("RESULT_COUNT_UNCERTAIN",),
            "已出现处罚记录行，但无法可靠读取记录总数。",
        )
    return None


async def export_gsxt_dom_diagnostic(page, stage, output_dir=None):
    return await asyncio.wait_for(
        _export_gsxt_dom_diagnostic(page, stage, output_dir), DIAGNOSTIC_TIMEOUT_SECONDS,
    )


async def _export_gsxt_dom_diagnostic(
    page,
    stage: str,
    output_dir: Path | None = None,
) -> Path:
    """导出公开 DOM 结构；不读取 Cookie、本地存储或账号密码。"""
    payload = await _evaluate(page,
        r"""
        () => {
            const normalize = (value) => (value || "")
                .replace(/\s+/g, " ").trim();
            const visible = (element) => Boolean(element && (
                element.offsetWidth || element.offsetHeight ||
                element.getClientRects().length
            ));
            const describe = (element) => ({
                tag: element.tagName,
                id: element.id || "",
                class: typeof element.className === "string"
                    ? element.className : "",
                role: element.getAttribute("role") || "",
                type: element.getAttribute("type") || "",
                placeholder: element.getAttribute("placeholder") || "",
                text: normalize(element.innerText || element.textContent)
                    .slice(0, 1000),
                href: element.getAttribute("href") || "",
                outer_html: element.outerHTML.slice(0, 3000)
            });
            const all = Array.from(document.querySelectorAll("body *"));
            const relevant = all.filter((element) => {
                if (!visible(element)) return false;
                const text = normalize(element.innerText || element.textContent);
                const placeholder = normalize(
                    element.getAttribute("placeholder")
                );
                return element.matches("input, button, table, [role='button']") ||
                    text === "行政处罚信息" ||
                    placeholder.includes("企业") ||
                    /统一社会信用代码/.test(text) ||
                    /共\s*\d+\s*(条|页)/.test(text);
            }).slice(0, 300).map(describe);
            return {
                generated_at: new Date().toISOString(),
                url: location.href,
                title: document.title,
                ready_state: document.readyState,
                relevant_elements: relevant
            };
        }
        """
    )
    output_root = output_dir or (Path(__file__).resolve().parents[2] / "output")
    output_root.mkdir(parents=True, exist_ok=True)
    token = datetime.now(SHANGHAI_TZ).strftime("%Y%m%d_%H%M%S")
    path = output_root / f"GSXT_DOM诊断_{safe_filename(stage)}_{token}.json"
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


async def _visible_locators(locator) -> list[Any]:
    visible = []
    for index in range(await locator.count()):
        candidate = locator.nth(index)
        try:
            if await candidate.is_visible():
                visible.append(candidate)
        except Exception:
            continue
    return visible


async def _find_home_search_input(page):
    candidates = []
    for locator in await _visible_locators(page.locator("input")):
        placeholder = str(await locator.get_attribute("placeholder") or "")
        if "企业" in placeholder or "主体" in placeholder:
            candidates.append(locator)
    if len(candidates) != 1:
        raise GsxtPageStructureError(
            "首页企业查询输入框无法唯一确定："
            f"符合语义的可见输入框数量为 {len(candidates)}。"
        )
    return candidates[0]


async def _find_search_control_near_input(search_input):
    for depth in range(1, 6):
        ancestor = search_input.locator(
            "xpath=" + "/".join([".."] * depth)
        )
        controls = ancestor.locator(
            "button, input[type='submit'], [role='button'], a, span"
        )
        matches = []
        for control in await _visible_locators(controls):
            text = normalize_control_label(await control.inner_text())
            value = normalize_control_label(
                await control.get_attribute("value")
            )
            if text in {"查询", "搜索"} or value in {"查询", "搜索"}:
                matches.append(control)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise GsxtPageStructureError(
                "企业查询输入框附近出现多个查询控件，未自动点击。"
            )
    raise GsxtPageStructureError("企业查询输入框附近未找到唯一查询控件。")


async def prepare_gsxt_home(page, home_url: str) -> None:
    """返回用户接管的同一首页，保留实名登录后的正确域名与会话。"""
    if not is_gsxt_query_home_url(home_url):
        raise GsxtError(f"拒绝返回未确认的 GSXT 首页 URL：{home_url}")
    await page.bring_to_front()
    response = await page.goto(
        home_url,
        wait_until="domcontentloaded",
        timeout=60_000,
    )
    await page.wait_for_timeout(2_000)
    if response is not None and response.status >= 400:
        raise GsxtError(f"GSXT 首页返回 HTTP {response.status}。")
    await validate_gsxt_home(page)


async def _detect_login_or_verification(page) -> bool:
    return bool(
        await _evaluate(page,
            r"""
            () => {
                const text = (
                    (document.title || "") + " " +
                    (document.body?.innerText || "")
                )
                    .replace(/\s+/g, " ");
                const url = location.href.toLowerCase();
                return /login|signin/.test(url) || [
                    "请登录后",
                    "登录后查看",
                    "拖动滑块",
                    "安全验证",
                    "访问验证"
                ].some((marker) => text.includes(marker));
            }
            """
        )
    )


async def _detect_environment_check(page) -> bool:
    return bool(
        await _evaluate(page,
            r"""
            () => {
                const text = `${document.title || ""} ${
                    document.body?.innerText || ""
                }`;
                return /Environment Checking/i.test(text) ||
                    text.includes("环境检查") || text.includes("环境检测");
            }
            """
        )
    )


def classify_gsxt_query_gate(snapshot: dict[str, Any]) -> str:
    """区分验证码、登录失效、官网拒绝查询与可继续查询；验证码优先。"""
    if bool(snapshot.get("captcha_required")):
        return "CAPTCHA_REQUIRED"
    if bool(snapshot.get("login_required")):
        return "LOGIN_REQUIRED"
    if snapshot.get("search_page") and snapshot.get("ready_state") == "complete":
        status = snapshot.get("response_status")
        if isinstance(status, int) and status >= 400:
            return "SEARCH_REJECTED"
        if (
            not snapshot.get("body_text_length")
            and not snapshot.get("visible_element_count")
        ):
            return "SEARCH_BLANK"
    return ""


def _is_transient_navigation_error(exc: Exception) -> bool:
    """仅容忍验证码放行时由正常页面跳转造成的短暂上下文失效。"""
    message = str(exc).lower()
    return any(
        marker in message
        for marker in (
            "execution context was destroyed",
            "cannot find context with specified id",
            "frame was detached",
            "navigation interrupted",
        )
    )


async def inspect_gsxt_query_gate(page) -> dict[str, Any]:
    """只识别可见人工验证状态，不读取或尝试解答验证码。"""
    return await _evaluate(page,
        r"""
        () => {
            const visible = (element) => Boolean(element && (
                element.offsetWidth || element.offsetHeight ||
                element.getClientRects().length
            ));
            const normalize = (value) => (value || "")
                .replace(/\s+/g, " ").trim();
            const all = Array.from(document.querySelectorAll("body *"));
            const visibleElements = all.filter(visible);
            const bodyText = normalize(document.body?.innerText || "");
            const url = location.href.toLowerCase();
            const captchaPhrases = [
                "请输入验证码",
                "验证码",
                "请完成验证",
                "点击验证",
                "拖动滑块",
                "滑块验证",
                "请依次点击",
                "请按顺序点击",
                "行为验证",
                "智能验证",
                "安全验证",
                "访问验证"
            ];
            const bodyCaptchaMarker = captchaPhrases.some(
                (marker) => bodyText.includes(marker)
            );
            const captchaNamePattern = /captcha|verify|verification|geetest|yidun|jigsaw|tncode/i;
            const captchaElements = visibleElements.filter((element) => {
                const descriptor = [
                    element.id,
                    typeof element.className === "string"
                        ? element.className : "",
                    element.getAttribute("name"),
                    element.getAttribute("aria-label"),
                    element.getAttribute("title"),
                    element.getAttribute("placeholder"),
                    element.getAttribute("src")
                ].filter(Boolean).join(" ");
                if (!captchaNamePattern.test(descriptor)) return false;
                const box = element.getBoundingClientRect();
                return box.width >= 20 && box.height >= 20;
            });
            const challengeDialogs = visibleElements.filter((element) => {
                const role = element.getAttribute("role") || "";
                const style = getComputedStyle(element);
                const isDialog = role === "dialog" ||
                    element.matches("dialog") ||
                    style.position === "fixed";
                if (!isDialog) return false;
                const text = normalize(element.innerText || element.textContent);
                return captchaPhrases.some((marker) => text.includes(marker));
            });
            const loginRequired = /login|signin/.test(url) || [
                "请登录后",
                "登录后查看",
                "登录已失效",
                "登录状态已失效",
                "重新登录"
            ].some((marker) => bodyText.includes(marker));
            return {
                captcha_required: bodyCaptchaMarker ||
                    captchaElements.length > 0 ||
                    challengeDialogs.length > 0,
                login_required: loginRequired,
                captcha_element_count: captchaElements.length,
                challenge_dialog_count: challengeDialogs.length,
                body_markers: captchaPhrases.filter(
                    (marker) => bodyText.includes(marker)
                ).slice(0, 10),
                // 官网拒绝查询时，结果页是 HTTP 4xx 的空白文档。
                search_page: /\/corp-query-search/i.test(location.pathname),
                ready_state: document.readyState,
                response_status: (() => {
                    const entry = performance.getEntriesByType(
                        "navigation")[0];
                    return entry && typeof entry.responseStatus === "number" &&
                        entry.responseStatus > 0
                        ? entry.responseStatus : null;
                })(),
                body_text_length: bodyText.length,
                visible_element_count: visibleElements.length,
                url: location.href,
                title: document.title
            };
        }
        """
    )


async def _inspect_subject_candidates(page, expected_name: str):
    return await _evaluate(page,
        r"""
        (expectedName) => {
            const normalize = (value) => (value || "")
                .normalize("NFKC").replace(/\s+/g, "").trim();
            const clean = (value) => (value || "")
                .normalize("NFKC").replace(/\s+/g, " ").trim();
            const visible = (element) => Boolean(element && (
                element.offsetWidth || element.offsetHeight ||
                element.getClientRects().length
            ));
            const codePattern = /[0-9A-HJ-NPQRTUWXY]{18}/g;
            const expected = normalize(expectedName);
            const matches = [];
            const seen = new Set();
            let cards = Array.from(document.querySelectorAll(
                "a.search_list_item[href], a[class~='search_list_item'][href]"
            )).filter(visible);

            // 兼容同一结果卡片类名轻微变化，但仍要求链接内部同时具有
            // 主体标题和“统一社会信用代码”业务标签。
            if (!cards.length) {
                cards = Array.from(document.querySelectorAll("a[href]"))
                    .filter((card) => {
                        if (!visible(card)) return false;
                        const heading = card.querySelector("h1, h2, h3, h4");
                        const text = clean(
                            card.innerText || card.textContent
                        );
                        return Boolean(
                            heading && text.includes("统一社会信用代码")
                        );
                    });
            }

            for (const card of cards) {
                const heading = card.querySelector(
                    "h1, h2, h3, h4, .entName, .corp_name, .company-name"
                );
                if (!heading || !visible(heading)) continue;
                const name = clean(
                    heading.innerText || heading.textContent
                );
                if (!name || !normalize(name).includes(expected)) continue;

                const text = clean(card.innerText || card.textContent);
                const labelledCode = text.match(
                    /统一社会信用代码\s*[:：]?\s*([0-9A-HJ-NPQRTUWXY]{18})/i
                );
                const codes = Array.from(
                    new Set(text.match(codePattern) || [])
                );
                const creditCode = labelledCode
                    ? labelledCode[1]
                    : (codes.length === 1 ? codes[0] : "");
                if (!creditCode) continue;

                const href = card.href || "";
                const key = [
                    normalize(name),
                    creditCode.toUpperCase(),
                    href
                ].join("|");
                if (seen.has(key)) continue;
                seen.add(key);
                matches.push({
                    name,
                    credit_code: creditCode,
                    href,
                    text: text.slice(0, 1000)
                });
            }
            return matches;
        }
        """,
        expected_name,
    )


async def wait_for_gsxt_subject_candidates(
    page,
    company_name: str,
    index: int,
    total: int,
    status_callback=None,
) -> tuple[list[dict[str, Any]], bool]:
    """自动等待人工验证放行和主体结果稳定；验证码期间绝不解析主体。"""
    _ = (index, total)
    result_elapsed_ms = 0
    captcha_elapsed_ms = 0
    stable_polls = 0
    last_signature = ""
    captcha_seen = False
    captcha_active = False
    blank_polls = 0
    result_deadline = time.monotonic() + STATE_TIMEOUT_MS / 1000
    captcha_deadline = None

    while result_elapsed_ms <= STATE_TIMEOUT_MS:
        if captcha_active and captcha_deadline is not None and time.monotonic() >= captcha_deadline:
            raise GsxtManualVerificationError("CAPTCHA_MANUAL_TIMEOUT", "人工验证等待超时，请处理验证后点击「继续」。")
        if not captcha_active and time.monotonic() >= result_deadline:
            break
        try:
            if await _detect_environment_check(page):
                await validate_gsxt_home(page)

            gate = await inspect_gsxt_query_gate(page)
        except Exception as exc:
            if not _is_transient_navigation_error(exc):
                raise
            await page.wait_for_timeout(STATE_POLL_MS)
            if captcha_seen:
                captcha_elapsed_ms += STATE_POLL_MS
                if captcha_elapsed_ms > CAPTCHA_WAIT_TIMEOUT_MS:
                    raise GsxtManualVerificationError(
                        "CAPTCHA_MANUAL_TIMEOUT",
                        "验证码或验证后的页面跳转在 5 分钟内未完成。"
                        "Octo 未识别、填写或绕过验证码，已停止剩余企业。",
                    ) from exc
            else:
                result_elapsed_ms += STATE_POLL_MS
            continue

        gate_state = classify_gsxt_query_gate(gate)
        if gate_state == "SEARCH_BLANK":
            blank_polls += 1
            if blank_polls >= SEARCH_BLANK_POLLS:
                gate_state = "SEARCH_REJECTED"
        else:
            blank_polls = 0
        if gate_state == "SEARCH_REJECTED":
            status = gate.get("response_status")
            raise GsxtSearchRejectedError(
                "官网拒绝了本次查询，结果页为空白"
                + (f"（HTTP {status}）" if status else "")
                + "。这通常是官网风控或临时故障，不代表企业不存在。"
            )
        if gate_state == "LOGIN_REQUIRED":
            raise GsxtLoginRequiredError(
                "提交企业查询后登录状态失效，请重新登录后再启动批次。"
            )
        if gate_state == "CAPTCHA_REQUIRED":
            if not captcha_active:
                captcha_deadline = time.monotonic() + CAPTCHA_WAIT_TIMEOUT_MS / 1000
                if status_callback:
                    status_callback("等待人工验证码：请在专用 Edge 中完成，验证后自动继续")
            captcha_seen = True
            captcha_active = True
            stable_polls = 0
            last_signature = ""
            if captcha_elapsed_ms >= CAPTCHA_WAIT_TIMEOUT_MS:
                raise GsxtManualVerificationError(
                    "CAPTCHA_MANUAL_TIMEOUT",
                    "验证码在 5 分钟内未消失。Octo 未识别、填写或绕过"
                    "验证码，已停止剩余企业，避免在验证页面产生错误结果。",
                )
            await page.wait_for_timeout(STATE_POLL_MS)
            captcha_elapsed_ms += STATE_POLL_MS
            continue

        if captcha_active:
            # 只以页面状态为准：验证码消失后重新给结果页完整的稳定等待时间，
            # 无需用户返回 Gradio 再确认。
            captcha_active = False
            if status_callback:
                status_callback("验证码已通过，等待企业查询结果")
            result_elapsed_ms = 0
            result_deadline = time.monotonic() + STATE_TIMEOUT_MS / 1000
            stable_polls = 0
            last_signature = ""

        raw_candidates = await _inspect_subject_candidates(page, company_name)
        if raw_candidates:
            signature = json.dumps(
                raw_candidates,
                ensure_ascii=False,
                sort_keys=True,
            )
            if signature == last_signature:
                stable_polls += 1
            else:
                last_signature = signature
                stable_polls = 1
            if stable_polls >= STATE_STABLE_POLLS:
                return raw_candidates, captcha_seen
        else:
            stable_polls = 0
            last_signature = ""

        await page.wait_for_timeout(STATE_POLL_MS)
        result_elapsed_ms += STATE_POLL_MS

    if captcha_seen:
        try:
            final_gate = classify_gsxt_query_gate(
                await inspect_gsxt_query_gate(page)
            )
        except Exception as exc:
            if not _is_transient_navigation_error(exc):
                raise
            final_gate = ""
        if final_gate == "CAPTCHA_REQUIRED":
            raise GsxtManualVerificationError(
                "CAPTCHA_NOT_CLEARED",
                "验证码仍未消失，未读取主体或生成业务结论。",
            )
    raise GsxtPageLoadTimeout("查询结果未在规定时间内加载，未据此判断企业不存在；恢复查询首页后点击「继续」。")


async def _click_subject_candidate(
    page,
    candidate: SubjectCandidate,
) -> Any:
    before_pages = list(page.context.pages)
    original_url = page.url
    clicked = await _evaluate(page,
        r"""
        ({expectedName, expectedCode, expectedHref}) => {
            const normalize = (value) => (value || "")
                .normalize("NFKC").replace(/\s+/g, "").trim();
            const clean = (value) => (value || "")
                .normalize("NFKC").replace(/\s+/g, " ").trim();
            const visible = (element) => Boolean(element && (
                element.offsetWidth || element.offsetHeight ||
                element.getClientRects().length
            ));
            const expected = normalize(expectedName);
            let cards = Array.from(document.querySelectorAll(
                "a.search_list_item[href], a[class~='search_list_item'][href]"
            )).filter(visible);
            if (!cards.length) {
                cards = Array.from(document.querySelectorAll("a[href]"))
                    .filter((card) => {
                        if (!visible(card)) return false;
                        const heading = card.querySelector("h1, h2, h3, h4");
                        const text = clean(
                            card.innerText || card.textContent
                        );
                        return Boolean(
                            heading && text.includes("统一社会信用代码")
                        );
                    });
            }

            const logical = new Map();
            for (const card of cards) {
                const heading = card.querySelector(
                    "h1, h2, h3, h4, .entName, .corp_name, .company-name"
                );
                if (!heading || !visible(heading)) continue;
                const name = clean(
                    heading.innerText || heading.textContent
                );
                const text = clean(card.innerText || card.textContent);
                const href = card.href || "";
                if (normalize(name) !== expected ||
                    !text.includes(expectedCode)) continue;
                if (expectedHref && href !== expectedHref) continue;

                const key = [
                    normalize(name),
                    expectedCode,
                    href
                ].join("|");
                if (!logical.has(key)) logical.set(key, []);
                logical.get(key).push(card);
            }

            const groups = Array.from(logical.values());
            const domCount = groups.reduce(
                (count, group) => count + group.length,
                0
            );
            if (groups.length !== 1) {
                return {
                    clicked: false,
                    logical_count: groups.length,
                    dom_count: domCount
                };
            }
            document.querySelectorAll('[data-octo-gsxt-subject-target]')
                .forEach((node) => node.removeAttribute('data-octo-gsxt-subject-target'));
            groups[0][0].setAttribute('data-octo-gsxt-subject-target', 'true');
            return {
                clicked: true,
                logical_count: 1,
                dom_count: groups[0].length
            };
        }
        """,
        {
            "expectedName": candidate.name,
            "expectedCode": candidate.credit_code,
            "expectedHref": candidate.href,
        },
    )
    if not clicked.get("clicked"):
        raise GsxtPageStructureError(
            "准备进入详情时主体链接无法唯一确定："
            f"逻辑主体链接数量为 {clicked.get('logical_count', 0)}，"
            f"DOM 节点数量为 {clicked.get('dom_count', 0)}。"
        )

    # 真实浏览器点击产生用户手势；DOM click() 可能被弹窗限制拦住。
    await page.locator('[data-octo-gsxt-subject-target="true"]').click(timeout=15_000)
    deadline = time.monotonic() + STATE_TIMEOUT_MS / 1000
    while True:
        new_pages = [item for item in page.context.pages if item not in before_pages and not item.is_closed()]
        if new_pages:
            detail_page = new_pages[-1]
            await detail_page.wait_for_url(lambda url: str(url) not in {'', 'about:blank'}, timeout=STATE_TIMEOUT_MS)
            break
        if page.url != original_url:
            detail_page = page
            break
        if time.monotonic() >= deadline:
            raise GsxtPageLoadTimeout("点击企业后未打开详情页，请检查浏览器是否拦截了弹出窗口，再恢复首页继续。")
        await asyncio.sleep(STATE_POLL_MS / 1000)
    await detail_page.wait_for_load_state("domcontentloaded", timeout=60_000)
    await detail_page.bring_to_front()
    return detail_page


async def _inspect_detail_subject(
    page,
    candidate: SubjectCandidate,
) -> None:
    if re.search(r"/(?:[^/?]*login|[^/?]*signin)", str(getattr(page, "url", "")), re.I):
        raise GsxtLoginRequiredError("打开企业详情时登录已失效；重新登录并恢复首页后点击「继续」。")
    verified = await _evaluate(page,
        r"""
        ({expectedName, expectedCode}) => {
            const normalize = (value) => (value || "")
                .normalize("NFKC").replace(/\s+/g, "").trim();
            const visibleTexts = Array.from(document.querySelectorAll("body *"))
                .filter((element) => element.offsetWidth || element.offsetHeight ||
                    element.getClientRects().length)
                .map((element) => normalize(
                    element.innerText || element.textContent
                ));
            return {
                name: visibleTexts.some((text) => text === normalize(expectedName)),
                code: visibleTexts.some((text) => text.includes(expectedCode))
            };
        }
        """,
        {
            "expectedName": candidate.name,
            "expectedCode": candidate.credit_code,
        },
    )
    if not verified.get("name") or not verified.get("code"):
        raise GsxtDetailNotReady(
            "详情页企业名称或统一社会信用代码与搜索结果不一致。"
        )


async def _wait_for_detail_readiness(operation):
    deadline = time.monotonic() + STATE_TIMEOUT_MS / 1000
    while True:
        try:
            return await asyncio.wait_for(operation(), max(0.001, deadline - time.monotonic()))
        except GsxtDetailNotReady as exc:
            if time.monotonic() >= deadline:
                raise GsxtPageLoadTimeout(str(exc)) from exc
            await asyncio.sleep(STATE_POLL_MS / 1000)
        except TimeoutError as exc:
            raise GsxtPageLoadTimeout("企业详情加载超时；恢复查询首页后点击「继续」。") from exc


async def _verify_detail_subject(page, candidate):
    await _wait_for_detail_readiness(lambda: _inspect_detail_subject(page, candidate))


async def _open_detail_section(page, expected_label: str) -> None:
    await _wait_for_detail_readiness(lambda: _try_open_detail_section(page, expected_label))


async def _try_open_detail_section(page, expected_label: str) -> None:
    resolution = await _evaluate(page,
        r"""
        (expectedLabel) => {
            const normalize = (value) => (value || "")
                .normalize("NFKC").replace(/\s+/g, "").trim();
            const matchesLabel = (value) => {
                const actual = normalize(value);
                const expected = normalize(expectedLabel);
                if (actual === expected) return true;
                const prefix = actual.replace(/(?:\.\.\.|…)+$/g, "");
                return prefix.length >= 6 && actual !== prefix &&
                    expected.startsWith(prefix);
            };
            const visible = (element) => Boolean(element && (
                element.offsetWidth || element.offsetHeight ||
                element.getClientRects().length
            ));
            const actionableSelector = [
                "a",
                "button",
                "[role='button']",
                "[role='tab']",
                "[role='link']",
                "[data-target]",
                ".js-summary-jump"
            ].join(",");
            const exactNodes = Array.from(
                document.querySelectorAll("body *")
            ).filter((element) => (
                visible(element) &&
                (
                    matchesLabel(element.innerText || element.textContent) ||
                    matchesLabel(element.getAttribute("title")) ||
                    matchesLabel(element.getAttribute("aria-label"))
                )
            ));
            const seenElements = new Set();
            const candidates = [];

            for (const node of exactNodes) {
                const actionable = node.matches(actionableSelector)
                    ? node
                    : node.closest(actionableSelector);
                if (!actionable || !visible(actionable) ||
                        seenElements.has(actionable)) {
                    continue;
                }
                seenElements.add(actionable);
                const target = (
                    actionable.getAttribute("data-target") ||
                    actionable.getAttribute("aria-controls") ||
                    actionable.getAttribute("href") ||
                    actionable.getAttribute("data-tag-name") ||
                    actionable.getAttribute("data-menu-en") ||
                    ""
                ).trim();
                const logicalKey = target
                    ? `target:${target}`
                    : `element:${candidates.length}`;
                const role = (
                    actionable.getAttribute("role") || ""
                ).toLowerCase();
                const tag = actionable.tagName.toUpperCase();
                const className = typeof actionable.className === "string"
                    ? actionable.className
                    : "";
                let score = 0;
                if (className.includes("result-menu__sub-btn")) score += 100;
                if (role === "button") score += 40;
                if (tag === "BUTTON") score += 30;
                if (actionable.hasAttribute("data-target")) score += 20;
                if (className.includes("js-summary-jump")) score += 10;
                candidates.push({
                    element: actionable,
                    logicalKey,
                    target,
                    score
                });
            }

            const logicalGroups = new Map();
            for (const candidate of candidates) {
                if (!logicalGroups.has(candidate.logicalKey)) {
                    logicalGroups.set(candidate.logicalKey, []);
                }
                logicalGroups.get(candidate.logicalKey).push(candidate);
            }
            if (logicalGroups.size !== 1) {
                return {
                    clicked: false,
                    logical_count: logicalGroups.size,
                    dom_count: candidates.length,
                    target: ""
                };
            }

            const group = Array.from(logicalGroups.values())[0]
                .sort((left, right) => right.score - left.score);
            const selected = group[0];
            selected.element.scrollIntoView({
                block: "center",
                inline: "nearest"
            });
            selected.element.click();
            return {
                clicked: true,
                logical_count: 1,
                dom_count: candidates.length,
                target: selected.target
            };
        }
        """,
        expected_label,
    )
    if not resolution.get("clicked"):
        error_type = GsxtDetailNotReady if resolution.get("logical_count", 0) == 0 else GsxtPageStructureError
        raise error_type(
            f"详情页无法唯一定位“{expected_label}”入口："
            f"逻辑目标数量为 {resolution.get('logical_count', 0)}，"
            f"可见控件数量为 {resolution.get('dom_count', 0)}。"
        )
    await page.wait_for_timeout(1_500)


async def _open_penalty_section(page) -> None:
    """保留原单项入口，供处罚板块专项逻辑和兼容测试使用。"""
    await _open_detail_section(page, GSXT_PENALTY_LABEL)


async def _open_required_detail_sections(page) -> None:
    """依次展开截图所需的处罚、经营异常与严重违法失信板块。"""
    for section_label in GSXT_REQUIRED_DETAIL_SECTION_LABELS:
        await _open_detail_section(page, section_label)


async def inspect_penalty_section(page) -> dict[str, Any]:
    return await _evaluate(page,
        r"""
        () => {
            const normalize = (value) => (value || "")
                .replace(/\s+/g, " ").trim();
            const visible = (element) => Boolean(element && (
                element.offsetWidth || element.offsetHeight ||
                element.getClientRects().length
            ));
            const bodyText = normalize(document.body?.innerText);
            const loginRequired = [
                "请登录后", "登录后查看", "拖动滑块",
                "安全验证", "访问验证"
            ].some((marker) => bodyText.includes(marker));

            // 表格为空时 DataTables 会渲染一行“暂无……”占位行，它不是处罚记录。
            const isPlaceholderRow = (row) => {
                const cells = row.querySelectorAll("td");
                if (cells.length !== 1) return false;
                return cells[0].classList.contains("dataTables_empty") ||
                    /^(暂无|没有)/.test(normalize(cells[0].innerText ||
                        cells[0].textContent));
            };
            const headings = Array.from(document.querySelectorAll("body *"))
                .filter((element) => visible(element) &&
                    normalize(element.innerText || element.textContent) ===
                        "行政处罚信息");
            const candidates = [];
            for (const heading of headings) {
                let current = heading.parentElement;
                for (let depth = 0; current && depth < 8; depth += 1) {
                    const rows = Array.from(current.querySelectorAll("tr"))
                        .filter(visible)
                        .filter((row) => row.querySelectorAll("td").length > 0)
                        .filter((row) => !isPlaceholderRow(row));
                    const text = normalize(current.innerText || current.textContent);
                    const hasResultMeaning = rows.length > 0 ||
                        /共\s*(查询到)?\s*\d+\s*(条|页)/.test(text) ||
                        /(暂无|没有).*?(处罚|数据|信息)/.test(text);
                    if (hasResultMeaning) {
                        candidates.push({element: current, rows, text, depth});
                        break;
                    }
                    current = current.parentElement;
                }
            }
            if (!candidates.length) {
                return {
                    structure_ok: false,
                    login_required: loginRequired,
                    row_count: 0,
                    result_count: null,
                    total_pages: null,
                    current_page: null,
                    explicit_no_hit: false,
                    signature: ""
                };
            }
            candidates.sort((left, right) =>
                left.element.getBoundingClientRect().height -
                right.element.getBoundingClientRect().height
            );
            const selected = candidates[0];
            document.querySelectorAll("[data-octo-gsxt-penalty-section]")
                .forEach((element) =>
                    element.removeAttribute("data-octo-gsxt-penalty-section"));
            selected.element.setAttribute(
                "data-octo-gsxt-penalty-section", "true");

            // 新版页面写作“共 查询到 N 条记录 共 M 页”，旧版为“共 N 条”。
            const countMatch = selected.text.match(
                /共\s*(?:查询到)?\s*(\d+)\s*条/);
            const pagesMatch = selected.text.match(/共\s*(\d+)\s*页/);
            const loading = Array.from(selected.element.querySelectorAll(
                ".dataTables_processing"
            )).some(visible);
            const active = selected.element.querySelector(
                "[aria-current='page'], .active, .current"
            );
            const activeMatch = normalize(active?.textContent).match(/\d+/);
            const rowTexts = selected.rows.map((row) =>
                normalize(row.innerText || row.textContent));
            const explicitNoHit = (
                countMatch && Number.parseInt(countMatch[1], 10) === 0
            ) || [
                "暂无行政处罚信息",
                "暂无相关行政处罚信息",
                "没有找到行政处罚信息",
                "暂无数据"
            ].some((marker) => selected.text.includes(marker));
            let totalPages = pagesMatch
                ? Number.parseInt(pagesMatch[1], 10) : null;
            let resultCount = countMatch
                ? Number.parseInt(countMatch[1], 10) : null;
            if (rowTexts.length && totalPages === null) totalPages = 1;
            if (rowTexts.length && resultCount === null && totalPages === 1) {
                resultCount = rowTexts.length;
            }
            return {
                structure_ok: true,
                login_required: loginRequired,
                row_count: rowTexts.length,
                result_count: resultCount,
                total_pages: totalPages,
                current_page: activeMatch
                    ? Number.parseInt(activeMatch[0], 10)
                    : (totalPages === 1 ? 1 : null),
                explicit_no_hit: explicitNoHit,
                loading,
                signature: JSON.stringify({
                    rowTexts, resultCount, totalPages,
                    current: activeMatch ? activeMatch[0] : ""
                })
            };
        }
        """
    )


async def wait_for_stable_penalty_state(page) -> tuple[dict[str, Any], PenaltyOutcome]:
    elapsed = 0
    deadline = time.monotonic() + STATE_TIMEOUT_MS / 1000
    last_signature = None
    stable = 0
    state = {}
    while elapsed <= STATE_TIMEOUT_MS and time.monotonic() <= deadline:
        state = await inspect_penalty_section(page)
        outcome = classify_penalty_state(state)
        signature = state.get("signature")
        if outcome is not None:
            if "LOGIN_REQUIRED" in outcome.issues:
                return state, outcome
            if outcome.status in {CheckStatus.QUERY_FAILED, CheckStatus.PENDING_MANUAL_REVIEW}:
                # 页面框架先出现、数据稍后返回时，不能立即判成结构或记录数异常。
                last_signature = None
                stable = 0
                await page.wait_for_timeout(STATE_POLL_MS)
                elapsed += STATE_POLL_MS
                continue
            if signature and signature == last_signature:
                stable += 1
            else:
                last_signature = signature
                stable = 1
            if stable >= STATE_STABLE_POLLS:
                return state, outcome
        else:
            last_signature = None
            stable = 0
        await page.wait_for_timeout(STATE_POLL_MS)
        elapsed += STATE_POLL_MS
    return (
        state,
        PenaltyOutcome(
            CheckStatus.PENDING_MANUAL_REVIEW,
            None,
            None,
            ("RESULT_STATE_TIMEOUT",),
            "行政处罚板块未在规定时间内形成可可靠判定的稳定状态。",
        ),
    )


async def slow_scroll_full_page(page) -> None:
    await _evaluate(page, "window.scrollTo(0, 0)")
    previous_height = 0
    stable_height_polls = 0
    position = 0
    for _ in range(240):
        height = int(await _evaluate(page, "document.documentElement.scrollHeight"))
        viewport = int(await _evaluate(page, "window.innerHeight"))
        if height == previous_height:
            stable_height_polls += 1
        else:
            stable_height_polls = 0
            previous_height = height
        position = min(position + max(360, viewport // 2), height)
        await _evaluate(page, "value => window.scrollTo(0, value)", position)
        await page.wait_for_timeout(300)
        if position >= height - viewport and stable_height_polls >= 3:
            break
    else:
        raise GsxtError("页面缓慢滚动超过安全上限，未确认懒加载已经完成。")
    await page.wait_for_timeout(800)


async def _capture_with_header(page, path, **kwargs):
    return await asyncio.wait_for(
        _capture_with_header_impl(page, path, **kwargs), 30,
    )


async def _capture_with_header_impl(
    page,
    path: Path,
    *,
    moment: QueryMoment,
    company_name: str,
) -> None:
    raw_path = path.with_name(path.stem + "_raw.png")
    await page.screenshot(path=str(raw_path), full_page=True)
    add_evidence_header(
        raw_path,
        query_item=GSXT_QUERY_ITEM,
        company_name=company_name,
        query_time=moment.display,
        source_url=page.url,
        output_path=path,
    )
    raw_path.unlink(missing_ok=True)


async def _capture_full_detail(
    page,
    path: Path,
    *,
    moment: QueryMoment,
    company_name: str,
) -> None:
    await slow_scroll_full_page(page)
    await _capture_with_header(
        page,
        path,
        moment=moment,
        company_name=company_name,
    )


async def _go_to_next_penalty_page(page, previous_signature: str) -> None:
    clicked = await _evaluate(page,
        r"""
        () => {
            const root = document.querySelector(
                "[data-octo-gsxt-penalty-section='true']"
            );
            if (!root) return 0;
            const visible = (element) => Boolean(element && (
                element.offsetWidth || element.offsetHeight ||
                element.getClientRects().length
            ));
            const normalize = (value) => (value || "")
                .replace(/\s+/g, "").trim();
            const candidates = Array.from(root.querySelectorAll(
                "a, button, [role='button']"
            )).filter((element) => visible(element) &&
                ["下一页", "下页"].includes(normalize(element.textContent)) &&
                !element.disabled &&
                element.getAttribute("aria-disabled") !== "true" &&
                !element.classList.contains("disabled"));
            if (candidates.length !== 1) return candidates.length;
            candidates[0].click();
            return -1;
        }
        """
    )
    if clicked != -1:
        raise GsxtPaginationIncompleteError(
            "无法唯一定位可用的“下一页”控件："
            f"候选数量为 {clicked}。"
        )
    for _ in range(60):
        await page.wait_for_timeout(500)
        state = await inspect_penalty_section(page)
        if state.get("signature") and state.get("signature") != previous_signature:
            return
    raise GsxtPaginationIncompleteError("点击下一页后页面内容未发生稳定变化。")


def _json_result(record: SearchRecord) -> dict[str, Any]:
    payload = record.to_standard_dict()
    payload.update(
        {
            "page_title": record.page_title,
            "details": dict(record.extra_fields),
        }
    )
    return payload


async def search_single_company(
    page,
    company_name: str,
    index: int,
    total: int,
    output_dir: Path,
    *,
    home_url: str,
    reuse_current_home: bool = False,
    status_callback=None,
) -> tuple[SearchRecord, dict[str, Any], str, bool]:
    moment = QueryMoment.now()
    detail_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        GSXT_OUTPUT_NAME,
    )
    failure_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        GSXT_OUTPUT_NAME,
        detail="待人工复核现场",
    )
    record = SearchRecord(
        index=index,
        site_name=GSXT_SITE_NAME,
        keyword=company_name,
        check_type=GSXT_CHECK_TYPE,
        checked_at=moment.display,
        extra_fields={
            "查询事项": GSXT_PENALTY_LABEL,
            "匹配企业名称": "",
            "统一社会信用代码": "",
            "处罚记录总数": "",
            "处罚总页数": "",
            "实际保存页数": 0,
            "分页是否完整": False,
            "查询时间标识": moment.file_token,
            "人工验证码状态": "未触发",
            "备注": "",
        },
    )
    evidence: list[str] = []
    page_evidence: list[dict[str, Any]] = []
    stop_batch = False
    detail_page = page
    captcha_seen = False

    try:
        if reuse_current_home:
            await validate_gsxt_home(page)
        else:
            await prepare_gsxt_home(page, home_url)
        if await _detect_login_or_verification(page):
            raise GsxtLoginRequiredError("查询前页面要求登录或人工验证。")

        search_input = await _find_home_search_input(page)
        search_button = await _find_search_control_near_input(search_input)
        await search_input.fill(company_name)
        await search_button.click()
        if status_callback:
            status_callback("等待企业查询结果")
        raw_candidates, captcha_seen = (
            await wait_for_gsxt_subject_candidates(
                page=page,
                company_name=company_name,
                index=index,
                total=total,
                status_callback=status_callback,
            )
        )
        if captcha_seen:
            record.set_extra(人工验证码状态="人工完成后自动放行")
        candidate, candidate_issues, candidate_detail = (
            resolve_subject_candidate(company_name, raw_candidates)
        )
        if candidate is None:
            issues = list(candidate_issues)
            if captcha_seen:
                issues.append("CAPTCHA_MANUALLY_COMPLETED")
            record.set_check_result(
                CheckStatus.PENDING_MANUAL_REVIEW,
                check_type=GSXT_CHECK_TYPE,
                query_keyword=company_name,
                source_url=page.url,
                needs_review=True,
                issues=issues,
            )
            record.checked_at = moment.display
            record.set_extra(
                人工验证码状态=(
                    "人工完成后自动放行"
                    if captcha_seen
                    else "未触发"
                ),
                备注=candidate_detail,
            )
            try:
                await _capture_with_header(
                    page,
                    failure_path,
                    moment=moment,
                    company_name=company_name,
                )
                evidence.append(failure_path.name)
                record.screenshot_file = failure_path.name
                record.evidence_files = evidence
            except Exception as capture_error:
                record.issues.append("EVIDENCE_CAPTURE_FAILED")
                record.set_extra(
                    备注=f"{candidate_detail} 现场截图失败：{capture_error}"
                )
            return (
                record,
                _json_result(record),
                f"【{index}/{total}】{company_name}："
                f"PENDING_MANUAL_REVIEW - {candidate_detail}",
                False,
            )

        detail_page = await _click_subject_candidate(page, candidate)
        if status_callback:
            status_callback("等待企业详情和行政处罚信息加载")
        await _verify_detail_subject(detail_page, candidate)
        await _open_required_detail_sections(detail_page)
        state, outcome = await wait_for_stable_penalty_state(detail_page)

        record.page_title = await detail_page.title()
        record.set_extra(
            匹配企业名称=candidate.name,
            统一社会信用代码=candidate.credit_code,
            处罚记录总数=(
                outcome.result_count
                if outcome.result_count is not None
                else ""
            ),
            处罚总页数=(
                outcome.total_pages
                if outcome.total_pages is not None
                else ""
            ),
        )

        if outcome.status in {
            CheckStatus.QUERY_FAILED,
            CheckStatus.PENDING_MANUAL_REVIEW,
        }:
            if "LOGIN_REQUIRED" in outcome.issues or "RESULT_STATE_TIMEOUT" in outcome.issues:
                stop_batch = True
            record.set_check_result(
                outcome.status,
                check_type=GSXT_CHECK_TYPE,
                query_keyword=company_name,
                result_count=outcome.result_count,
                source_url=detail_page.url,
                needs_review=(
                    outcome.status is CheckStatus.PENDING_MANUAL_REVIEW
                ),
                issues=list(outcome.issues),
                error_message=(
                    outcome.detail
                    if outcome.status is CheckStatus.QUERY_FAILED
                    else ""
                ),
            )
            record.checked_at = moment.display
            record.set_extra(备注=outcome.detail)
            try:
                await _capture_with_header(
                    detail_page,
                    failure_path,
                    moment=moment,
                    company_name=company_name,
                )
                evidence.append(failure_path.name)
            except Exception:
                record.issues.append("EVIDENCE_CAPTURE_FAILED")
            try:
                diagnostic = await export_gsxt_dom_diagnostic(
                    detail_page,
                    outcome.issues[0] if outcome.issues else "结果状态异常",
                    output_dir,
                )
                evidence.append(diagnostic.name)
                record.set_extra(DOM诊断文件=diagnostic.name)
            except Exception:
                pass
            record.screenshot_file = evidence[0] if evidence else ""
            record.evidence_files = list(dict.fromkeys(evidence))
            return (
                record,
                _json_result(record),
                f"【{index}/{total}】{company_name}："
                f"{outcome.status.value} - {outcome.detail}",
                stop_batch,
            )

        # 每家只保存带证据头的整页截图；它同时覆盖行政处罚板块的第 1 页。
        await _capture_full_detail(
            detail_page,
            detail_path,
            moment=moment,
            company_name=company_name,
        )
        evidence.append(detail_path.name)
        page_evidence.append(
            {
                "file": detail_path.name,
                "type": "company_detail_full_page",
                "page": 1 if outcome.status is CheckStatus.HIT else None,
                "url": detail_page.url,
                "query_time": moment.display,
            }
        )

        saved_pages = 0
        if outcome.status is CheckStatus.HIT:
            expected_pages = int(outcome.total_pages or 0)
            seen_signatures: set[str] = set()
            signature = ""
            for page_number in range(1, expected_pages + 1):
                if page_number > 1:
                    await _go_to_next_penalty_page(detail_page, signature)
                state, page_outcome = await wait_for_stable_penalty_state(
                    detail_page
                )
                if page_outcome.status is not CheckStatus.HIT:
                    raise GsxtPaginationIncompleteError(
                        f"第 {page_number} 页不再是稳定的 HIT 状态。"
                    )
                signature = str(state.get("signature") or "")
                if not signature or signature in seen_signatures:
                    raise GsxtPaginationIncompleteError(
                        f"第 {page_number} 页内容为空或与前页重复。"
                    )
                seen_signatures.add(signature)
                if page_number > 1:
                    # 翻页后的处罚记录同样以整页截图保存。
                    page_path = output_dir / company_screenshot_filename(
                        index,
                        company_name,
                        GSXT_OUTPUT_NAME,
                        detail=(
                            f"行政处罚_第{page_number:03d}页_"
                            f"共{expected_pages:03d}页"
                        ),
                    )
                    await _capture_with_header(
                        detail_page,
                        page_path,
                        moment=moment,
                        company_name=company_name,
                    )
                    evidence.append(page_path.name)
                    page_evidence.append(
                        {
                            "file": page_path.name,
                            "type": "company_detail_full_page",
                            "page": page_number,
                            "url": detail_page.url,
                            "query_time": moment.display,
                        }
                    )
                saved_pages += 1

            if saved_pages != expected_pages:
                raise GsxtPaginationIncompleteError(
                    f"官网总页数 {expected_pages}，实际保存 {saved_pages} 页。"
                )

        record.screenshot_file = detail_path.name
        result_issues = (
            ["CAPTCHA_MANUALLY_COMPLETED"]
            if captcha_seen
            else []
        )
        record.set_check_result(
            outcome.status,
            check_type=GSXT_CHECK_TYPE,
            query_keyword=company_name,
            result_count=outcome.result_count,
            source_url=detail_page.url,
            evidence_files=evidence,
            issues=result_issues,
        )
        record.checked_at = moment.display
        record.set_extra(
            实际保存页数=saved_pages,
            分页是否完整=True,
            人工验证码状态=(
                "人工完成后自动放行"
                if captcha_seen
                else "未触发"
            ),
            备注=outcome.detail,
            证据明细=json.dumps(page_evidence, ensure_ascii=False),
        )
        return (
            record,
            _json_result(record),
            f"【{index}/{total}】{company_name}：{outcome.status.value}",
            False,
        )

    except Exception as exc:
        status, issue, stop_batch = classify_gsxt_failure(exc)
        pending = status is CheckStatus.PENDING_MANUAL_REVIEW
        try:
            await _capture_with_header(
                detail_page,
                failure_path,
                moment=moment,
                company_name=company_name,
            )
            evidence.append(failure_path.name)
        except Exception:
            pass
        try:
            diagnostic = await export_gsxt_dom_diagnostic(
                detail_page,
                issue,
                output_dir,
            )
            evidence.append(diagnostic.name)
        except Exception:
            diagnostic = None
        record.screenshot_file = evidence[0] if evidence else ""
        record.set_check_result(
            status,
            check_type=GSXT_CHECK_TYPE,
            query_keyword=company_name,
            source_url=getattr(detail_page, "url", ""),
            evidence_files=evidence,
            needs_review=pending,
            issues=[issue],
            error_message=str(exc) if status is CheckStatus.QUERY_FAILED else "",
        )
        record.checked_at = moment.display
        record.set_extra(
            实际保存页数=sum(
                1 for item in page_evidence if item.get("page")
            ),
            分页是否完整=False,
            人工验证码状态=(
                "等待人工处理未完成"
                if isinstance(exc, GsxtManualVerificationError)
                else (
                    "人工完成后自动放行"
                    if captcha_seen
                    else "未触发"
                )
            ),
            备注=f"{type(exc).__name__}: {exc}",
            证据明细=json.dumps(page_evidence, ensure_ascii=False),
            DOM诊断文件=str(diagnostic) if diagnostic else "",
        )
        return (
            record,
            _json_result(record),
            f"【{index}/{total}】{company_name}：{status.value} - {exc}",
            stop_batch,
        )


def export_gsxt_batch(state: GsxtBatchState):
    """导出同一批次的最新记录；导出失败也保留可继续的断点。"""
    entries = [state.entries[i] for i in sorted(state.entries)]
    records = [entry.record for entry in entries]
    excel_path = json_path = zip_path = None
    export_errors = []
    try:
        excel_path = write_records_to_excel(
            records, state.output_dir / "GSXT行政处罚信息检索记录.xlsx",
        )
    except Exception as exc:
        export_errors.append(f"Excel 导出失败：{exc}")
    try:
        json_path = write_results_to_json(
            [entry.json_result for entry in entries],
            state.output_dir / "GSXT行政处罚信息检索结果.json",
        )
    except Exception as exc:
        export_errors.append(f"JSON 导出失败：{exc}")
    # 有失败的汇总文件时不提供可能包含旧台账的 ZIP。
    if not export_errors:
        try:
            zip_path = archive_output_dir(state.output_dir, include_root=True)
        except Exception as exc:
            export_errors.append(f"ZIP 导出失败：{exc}")
    counts = Counter(
        record.result_status.value for record in records
        if record.result_status is not None
    )
    pending = state.pending_indices
    if pending:
        next_index = pending[0]
        note = (
            f"尚有 {len(pending)} 家未完成；下一家为【{next_index}/{len(state.company_names)}】"
            f"{state.company_names[next_index - 1]}。\n"
            "请在专用 Edge 中恢复查询首页、完成登录或验证码，再点击「继续」。"
        )
    else:
        note = "本批次已处理完毕；待人工复核的业务结果仍需人工核对。"
    if state.last_error:
        note += f"\n暂停原因：{state.last_error}"
    if export_errors:
        note += "\n" + "\n".join(export_errors)
        note += "\n进度已保存；解决文件占用或磁盘问题后点击「继续」可重新导出。"
    message = (
        "国家企业信用信息公示系统—行政处罚信息本轮批量检索完成。\n"
        f"原批次企业数：{len(state.company_names)} 家\n"
        f"共生成：{len(records)} 条记录\n"
        f"HIT：{counts[CheckStatus.HIT.value]} 条\n"
        f"NO_HIT：{counts[CheckStatus.NO_HIT.value]} 条\n"
        f"QUERY_FAILED：{counts[CheckStatus.QUERY_FAILED.value]} 条\n"
        f"PENDING_MANUAL_REVIEW：{counts[CheckStatus.PENDING_MANUAL_REVIEW.value]} 条\n"
        f"保存目录：{state.output_dir}\n{note}\n\n"
        + "\n".join(entry.status_text for entry in entries)
    )
    return zip_path, excel_path, json_path, message


async def _wait_with_countdown(seconds: float, notify, message: str) -> None:
    """等待期间每 5 秒刷新一次剩余时间，让界面不像卡住。"""
    remaining = float(seconds)
    while remaining > 0:
        if notify is not None:
            notify(f"{message}（约 {int(remaining + 0.999)} 秒）")
        step = min(5.0, remaining)
        await asyncio.sleep(step)
        remaining -= step


async def _search_company_with_rejection_retry(
    *,
    page,
    company_name: str,
    index: int,
    total: int,
    output_dir: Path,
    home_url: str,
    reuse_current_home: bool,
    status_callback,
):
    """官网拒绝查询时冷却后自动重试当前企业，其余结果原样返回。"""
    for attempt in range(SEARCH_REJECTED_RETRIES + 1):
        result = await asyncio.wait_for(search_single_company(
            page=page,
            company_name=company_name,
            index=index,
            total=total,
            output_dir=output_dir,
            home_url=home_url,
            reuse_current_home=reuse_current_home and attempt == 0,
            status_callback=status_callback,
        ), timeout=COMPANY_TIMEOUT_SECONDS)
        record = result[0]
        if (
            "SEARCH_REJECTED" not in record.issues
            or attempt == SEARCH_REJECTED_RETRIES
        ):
            return result
        # 被拒那次只留下空白页现场；重试前删掉，避免与重试结果混在一起。
        for name in record.evidence_files:
            (output_dir / name).unlink(missing_ok=True)
        await _wait_with_countdown(
            SEARCH_REJECTED_COOLDOWN_SECONDS,
            status_callback,
            "官网拒绝了本次查询（空白页），冷却后自动重试",
        )
    return result


async def run_gsxt_penalty_batch_with_page(
    page,
    company_names_text: str,
    *,
    batch_state: GsxtBatchState | None = None,
    progress_callback=None,
):
    company_names = parse_keywords(company_names_text)
    if not company_names:
        return None, None, None, "请输入至少一个公司名称。"
    if batch_state is not None and company_names != batch_state.company_names:
        return None, None, None, "继续时的企业清单与原批次不同，未执行查询。"
    if batch_state is not None and not batch_state.pending_indices:
        return export_gsxt_batch(batch_state)

    home_url = page.url
    if not is_gsxt_query_home_url(home_url):
        return (
            None, None, None,
            "GSXT 批量任务未启动：当前接管页面不是已确认的查询首页。",
        )
    state = batch_state or GsxtBatchState(
        create_batch_output_dir(GSXT_OUTPUT_NAME), company_names, home_url,
    )
    state.home_url = home_url
    state.phase = "running"
    state.last_error = ""
    state.save()
    # 每次点击只尝试当前待处理清单一次，避免故障企业无限自动重试。
    pending = state.pending_indices
    try:
        for position, index in enumerate(pending):
            company_name = state.company_names[index - 1]
            state.current_index = index
            state.save()
            if progress_callback is not None:
                progress_callback(position, len(pending), f"【{index}/{len(company_names)}】{company_name}")
            notify = (
                lambda detail: progress_callback(position, len(pending), f"【{index}/{len(company_names)}】{company_name}：{detail}")
            ) if progress_callback is not None else None
            try:
                record, json_result, status_text, stop_batch = await _search_company_with_rejection_retry(
                    page=page,
                    company_name=company_name,
                    index=index,
                    total=len(company_names),
                    output_dir=state.output_dir,
                    home_url=home_url,
                    reuse_current_home=(position == 0),
                    status_callback=notify,
                )
            except TimeoutError:
                state.phase = "paused"
                state.last_error = f"【{index}/{len(company_names)}】{company_name}：本次查询长时间未完成，已暂停并保存进度。恢复查询首页后点击「继续」。"
                state.save()
                break
            except Exception as exc:
                # 包括未进入单企业异常处理的错误；保留该企业为待处理。
                state.phase = "paused"
                state.last_error = f"【{index}/{len(company_names)}】{company_name}：{type(exc).__name__}: {exc}"
                state.save()
                break
            state.record_result(record, json_result, status_text, stop_batch)
            state.current_index = None
            state.save()
            if stop_batch:
                state.phase = "paused"
                state.last_error = status_text
                break
            if position < len(pending) - 1:
                await _wait_with_countdown(
                    random.uniform(*COMPANY_PAUSE_SECONDS),
                    notify,
                    "已完成，稍停后查询下一家",
                )
        else:
            state.phase = "paused" if state.pending_indices else "completed"
    except asyncio.CancelledError:
        state.phase = "paused"
        state.last_error = "任务已中断，已保存进度，可点击「继续」。"
        state.save()
        raise
    except Exception as exc:
        state.phase = "paused"
        state.last_error = f"{type(exc).__name__}: {exc}"
        state.save()
    state.save()
    if progress_callback is not None:
        progress_callback(len(pending), len(pending), "本轮结束，正在整理已保存的结果")
    return export_gsxt_batch(state)
