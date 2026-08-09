"""中国证监会官网全文检索与证据留存。"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import re
import unicodedata
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from runners.common.browser_manager import (
    maximize_browser_window,
    restore_browser_window,
)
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
)
from runners.common.screenshot_manager import (
    add_evidence_header,
    capture_full_screen_with_system_clock,
)


CSRC_URL = "https://www.csrc.gov.cn/"
CSRC_SITE_NAME = "中国证券监督管理委员会"
CSRC_OUTPUT_NAME = "中国证监会网站"
CSRC_CHECK_TYPE = "csrc.full_site_search"
CSRC_QUERY_ITEM = "中国证监会网站全文检索"

CSRC_RESULT_TIMEOUT_MS = 60_000
CSRC_RESULT_POLL_MS = 500
CSRC_STABILITY_REQUIRED_POLLS = 3

CSRC_MANUAL_MARKERS = (
    "安全验证",
    "访问验证",
    "请输入验证码",
    "完成验证",
    "访问过于频繁",
)
CSRC_SITE_ERROR_MARKERS = (
    "系统繁忙",
    "服务异常",
    "请求失败",
    "页面加载失败",
    "暂时无法访问",
)
CSRC_NO_HIT_MARKERS = (
    "没有找到相关结果",
    "未找到相关结果",
    "暂无相关结果",
    "无相关结果",
    "很抱歉，没有找到",
)


class CsrcError(RuntimeError):
    """证监会检索模块基础异常。"""


class CsrcPageStructureError(CsrcError):
    """官网必要控件或结果结构无法可靠识别。"""


class CsrcNavigationError(CsrcError):
    """首页或结果页未在限定时间内完成跳转。"""


@dataclass(frozen=True)
class QueryMoment:
    display: str
    file_token: str

    @classmethod
    def now(cls) -> "QueryMoment":
        moment = datetime.now().astimezone()
        return cls(
            display=moment.strftime("%Y-%m-%d %H:%M:%S %z"),
            file_token=moment.strftime("%Y%m%d_%H%M%S"),
        )


@dataclass(frozen=True)
class CsrcOutcome:
    status: CheckStatus
    result_count: int | None
    detail: str
    issues: tuple[str, ...] = ()


def normalize_csrc_text(value: str) -> str:
    """统一全角字符与连续空白，供关键词回显和结果文字核对。"""
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", "", normalized).strip()


def is_csrc_url(url: str) -> bool:
    """仅接受中国证监会官方主域及其子域。"""
    try:
        hostname = (urlparse(str(url)).hostname or "").lower().rstrip(".")
    except Exception:
        return False
    return hostname == "csrc.gov.cn" or hostname.endswith(".csrc.gov.cn")


def parse_csrc_result_count(body_text: str) -> int | None:
    """从证监会结果页的“相关结果 N 个”等文案中提取数量。"""
    normalized = unicodedata.normalize("NFKC", str(body_text or ""))
    patterns = (
        r"相关结果\s*([0-9][0-9,，]*)\s*个",
        r"(?:共|找到)\s*([0-9][0-9,，]*)\s*(?:条|个)\s*(?:相关)?结果",
    )
    for pattern in patterns:
        match = re.search(pattern, normalized)
        if not match:
            continue
        digits = match.group(1).replace(",", "").replace("，", "")
        try:
            return int(digits)
        except ValueError:
            continue
    return None


def classify_csrc_result_state(state: dict[str, Any]) -> CsrcOutcome | None:
    """将稳定页面快照映射到标准业务状态；加载中返回 ``None``。"""
    if not state.get("official_domain"):
        return CsrcOutcome(
            CheckStatus.QUERY_FAILED,
            None,
            "结果页不属于 csrc.gov.cn 官方域名。",
            ("UNEXPECTED_RESULT_DOMAIN",),
        )

    if state.get("manual_review_required"):
        return CsrcOutcome(
            CheckStatus.PENDING_MANUAL_REVIEW,
            None,
            "官网出现安全验证或访问频繁提示，未自动处理。",
            ("MANUAL_VERIFICATION_REQUIRED",),
        )

    if state.get("site_error"):
        return CsrcOutcome(
            CheckStatus.QUERY_FAILED,
            None,
            "官网返回系统繁忙或服务异常提示。",
            ("SITE_ERROR",),
        )

    # 结果页必须回显当前完整关键词，避免把上一家企业的旧结果误截入证据。
    if not state.get("query_matches"):
        return None

    result_count = state.get("result_count")
    if isinstance(result_count, int) and result_count > 0:
        return CsrcOutcome(
            CheckStatus.HIT,
            result_count,
            f"官网显示相关结果 {result_count} 个。",
        )

    if result_count == 0 or state.get("explicit_no_hit"):
        return CsrcOutcome(
            CheckStatus.NO_HIT,
            0,
            "官网明确显示相关结果为 0。",
        )

    return None


async def _find_home_search_input(page):
    """按可见性、占位文字和页面位置唯一识别首页右上角检索框。"""
    marker = f"octo-csrc-search-{uuid4().hex}"
    snapshot = await page.evaluate(
        """
        (marker) => {
            const visible = (element) => {
                const rect = element.getBoundingClientRect();
                const style = window.getComputedStyle(element);
                return rect.width > 0 && rect.height > 0 &&
                    style.display !== "none" && style.visibility !== "hidden" &&
                    Number(style.opacity || 1) > 0;
            };
            const inputs = Array.from(document.querySelectorAll("input"))
                .filter(visible)
                .filter((input) => {
                    const type = (input.type || "text").toLowerCase();
                    return ["text", "search", ""].includes(type);
                })
                .map((input, index) => {
                    const rect = input.getBoundingClientRect();
                    const text = [
                        input.placeholder || "",
                        input.getAttribute("aria-label") || "",
                        input.title || "",
                        input.id || "",
                        input.className || "",
                    ].join(" ");
                    let score = 0;
                    if (text.includes("请输入关键字")) score += 140;
                    if (/关键字|关键词|搜索|检索/.test(text)) score += 80;
                    if (rect.left >= window.innerWidth * 0.48) score += 30;
                    if (rect.top <= window.innerHeight * 0.42) score += 25;
                    if (rect.width >= 220) score += 15;
                    if (input.closest("form")) score += 10;
                    return { input, index, score, rect: {
                        x: rect.x, y: rect.y, width: rect.width, height: rect.height,
                    }};
                })
                .sort((a, b) => b.score - a.score || a.index - b.index);

            if (!inputs.length || inputs[0].score < 80) {
                return { selected: false, candidate_count: inputs.length };
            }
            const topScore = inputs[0].score;
            const topCandidates = inputs.filter((item) => item.score === topScore);
            if (topCandidates.length !== 1) {
                return {
                    selected: false,
                    candidate_count: inputs.length,
                    tied_count: topCandidates.length,
                    top_score: topScore,
                };
            }
            inputs[0].input.setAttribute("data-octo-csrc-search", marker);
            return {
                selected: true,
                candidate_count: inputs.length,
                top_score: topScore,
                rect: inputs[0].rect,
            };
        }
        """,
        marker,
    )
    if not snapshot.get("selected"):
        raise CsrcPageStructureError(
            "证监会首页未找到唯一可见的右上角关键词检索框。"
        )
    locator = page.locator(f'[data-octo-csrc-search="{marker}"]')
    if await locator.count() != 1 or not await locator.is_visible():
        raise CsrcPageStructureError("证监会首页检索框在定位后已失效。")
    return locator


async def _find_search_control(page, search_input):
    """识别与首页检索框相邻的搜索图标；无法确认时由 Enter 键降级。"""
    input_box = await search_input.bounding_box()
    if not input_box:
        return None

    controls = page.locator(
        "button, input[type='submit'], input[type='image'], "
        "[role='button'], a"
    )
    candidates: list[tuple[float, Any]] = []
    for index in range(await controls.count()):
        control = controls.nth(index)
        try:
            if not await control.is_visible():
                continue
            box = await control.bounding_box()
            if not box:
                continue
            center_y = box["y"] + box["height"] / 2
            input_center_y = input_box["y"] + input_box["height"] / 2
            vertical_distance = abs(center_y - input_center_y)
            horizontal_gap = box["x"] - (
                input_box["x"] + input_box["width"]
            )
            if vertical_distance > max(45, input_box["height"]):
                continue
            if horizontal_gap < -80 or horizontal_gap > 180:
                continue
            metadata = await control.evaluate(
                """element => ({
                    text: (element.innerText || element.value || "").trim(),
                    type: (element.type || "").toLowerCase(),
                    label: [element.id || "", element.className || "",
                        element.title || "", element.getAttribute("aria-label") || ""
                    ].join(" ")
                })"""
            )
            score = 200 - vertical_distance - abs(horizontal_gap)
            if metadata.get("type") in {"submit", "image"}:
                score += 80
            if re.search(
                r"搜索|检索|查询|search",
                f"{metadata.get('text', '')} {metadata.get('label', '')}",
                re.IGNORECASE,
            ):
                score += 80
            candidates.append((score, control))
        except Exception:
            continue

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


async def prepare_csrc_home(page) -> None:
    """重新进入证监会首页并验证检索框，隔离上一家企业的结果状态。"""
    await page.bring_to_front()
    response = await page.goto(
        CSRC_URL,
        wait_until="domcontentloaded",
        timeout=60_000,
    )
    if response is not None and response.status >= 400:
        raise CsrcNavigationError(f"证监会首页返回 HTTP {response.status}。")
    await page.wait_for_timeout(1_000)
    if not is_csrc_url(page.url):
        raise CsrcNavigationError(f"证监会首页跳转到非官方域名：{page.url}")
    await _find_home_search_input(page)


async def _looks_like_result_page(page) -> bool:
    try:
        if "/guestweb" in str(page.url).lower():
            return True
        body = await page.locator("body").inner_text(timeout=1_000)
        return bool(re.search(r"相关结果\s*[0-9,，]+\s*个", body))
    except Exception:
        return False


async def _wait_for_result_page(
    context,
    home_page,
    *,
    pages_before: set[Any],
    home_url_before: str,
    timeout_ms: int = CSRC_RESULT_TIMEOUT_MS,
):
    """兼容官网搜索在新标签页打开或在当前标签页跳转两种行为。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_ms / 1_000
    last_new_page = None

    while loop.time() < deadline:
        new_pages = [
            candidate
            for candidate in context.pages
            if candidate not in pages_before and not candidate.is_closed()
        ]
        if new_pages:
            last_new_page = new_pages[-1]
            try:
                await last_new_page.wait_for_load_state(
                    "domcontentloaded",
                    timeout=3_000,
                )
            except Exception:
                pass
            if is_csrc_url(last_new_page.url) or await _looks_like_result_page(
                last_new_page
            ):
                await last_new_page.bring_to_front()
                return last_new_page

        if (
            not home_page.is_closed()
            and (
                home_page.url != home_url_before
                or await _looks_like_result_page(home_page)
            )
        ):
            await home_page.bring_to_front()
            return home_page

        await home_page.wait_for_timeout(250)

    if last_new_page is not None and not last_new_page.is_closed():
        await last_new_page.bring_to_front()
    raise CsrcNavigationError(
        "提交关键词后，证监会结果页未在 60 秒内打开。"
    )


async def inspect_csrc_result_state(page, keyword: str) -> dict[str, Any]:
    """读取当前结果页状态，不依赖易变的 CSS 类名。"""
    snapshot = await page.evaluate(
        """
        () => {
            const visible = (element) => {
                const rect = element.getBoundingClientRect();
                const style = window.getComputedStyle(element);
                return rect.width > 0 && rect.height > 0 &&
                    style.display !== "none" && style.visibility !== "hidden";
            };
            const bodyText = (document.body?.innerText || "").trim();
            const inputValues = Array.from(document.querySelectorAll("input"))
                .filter(visible)
                .map((input) => (input.value || "").trim())
                .filter(Boolean);
            const resultTexts = Array.from(document.querySelectorAll("a"))
                .filter(visible)
                .map((element) => (element.innerText || "").trim())
                .filter(Boolean)
                .slice(0, 40);
            const overlayTexts = Array.from(document.querySelectorAll(
                "[role='dialog'], .modal, [class*='captcha'], [id*='captcha'], " +
                "[class*='verify'], [id*='verify']"
            ))
                .filter(visible)
                .map((element) => (element.innerText || "").trim())
                .filter(Boolean)
                .slice(0, 20);
            return {
                body_text: bodyText.slice(0, 60000),
                input_values: inputValues,
                result_texts: resultTexts,
                overlay_texts: overlayTexts,
                title: document.title || "",
                ready_state: document.readyState,
            };
        }
        """
    )
    body_text = str(snapshot.get("body_text") or "")
    normalized_keyword = normalize_csrc_text(keyword)
    input_values = [str(value) for value in snapshot.get("input_values") or []]
    query_matches = any(
        normalize_csrc_text(value) == normalized_keyword
        for value in input_values
    )
    result_count = parse_csrc_result_count(body_text)
    explicit_no_hit = any(marker in body_text for marker in CSRC_NO_HIT_MARKERS)
    overlay_text = "\n".join(
        str(value) for value in snapshot.get("overlay_texts") or []
    )
    manual_review_required = any(
        marker in overlay_text for marker in CSRC_MANUAL_MARKERS
    ) or (
        result_count is None
        and len(body_text) < 12_000
        and any(marker in body_text for marker in CSRC_MANUAL_MARKERS)
    )
    site_error = (
        result_count is None
        and len(body_text) < 12_000
        and any(marker in body_text for marker in CSRC_SITE_ERROR_MARKERS)
    )
    result_texts = [str(value) for value in snapshot.get("result_texts") or []]

    return {
        **snapshot,
        "url": page.url,
        "official_domain": is_csrc_url(page.url),
        "query_matches": query_matches,
        "result_count": result_count,
        "explicit_no_hit": explicit_no_hit,
        "manual_review_required": manual_review_required,
        "site_error": site_error,
        "signature": json.dumps(
            {
                "url": page.url,
                "keyword": normalized_keyword if query_matches else "",
                "result_count": result_count,
                "no_hit": explicit_no_hit,
                "manual": manual_review_required,
                "site_error": site_error,
                "links": result_texts[:12],
            },
            ensure_ascii=False,
            sort_keys=True,
        ),
    }


async def wait_for_stable_csrc_result(
    page,
    keyword: str,
    timeout_ms: int = CSRC_RESULT_TIMEOUT_MS,
) -> tuple[dict[str, Any], CsrcOutcome]:
    """连续三次读取相同终态后才允许判定和截图。"""
    max_polls = max(
        CSRC_STABILITY_REQUIRED_POLLS,
        timeout_ms // CSRC_RESULT_POLL_MS,
    )
    previous_signature = None
    stable_polls = 0
    last_state: dict[str, Any] = {}

    for _ in range(max_polls):
        last_state = await inspect_csrc_result_state(page, keyword)
        outcome = classify_csrc_result_state(last_state)
        signature = last_state.get("signature") if outcome is not None else None

        if signature is not None:
            if signature == previous_signature:
                stable_polls += 1
            else:
                stable_polls = 1
        else:
            stable_polls = 0

        if outcome is not None and stable_polls >= CSRC_STABILITY_REQUIRED_POLLS:
            return last_state, outcome

        previous_signature = signature
        await page.wait_for_timeout(CSRC_RESULT_POLL_MS)

    return last_state, CsrcOutcome(
        CheckStatus.QUERY_FAILED,
        last_state.get("result_count"),
        "结果页在限定时间内未形成可核验的稳定终态。",
        ("RESULT_STATE_TIMEOUT",),
    )


async def _capture_page_with_header(
    page,
    target_path: Path,
    *,
    moment: QueryMoment,
    company_name: str,
) -> None:
    raw_path = target_path.with_name(f"{target_path.stem}_raw.png")
    try:
        await page.screenshot(path=str(raw_path), full_page=True)
        await asyncio.to_thread(
            add_evidence_header,
            raw_path,
            query_item=CSRC_QUERY_ITEM,
            company_name=company_name,
            query_time=moment.display,
            source_url=page.url,
            output_path=target_path,
        )
    finally:
        raw_path.unlink(missing_ok=True)


async def _capture_system_clock_evidence(page, target_path: Path) -> bool:
    """最大化 Chrome、把指针移到屏幕顶部并保存原始整屏现场。"""
    await page.bring_to_front()
    try:
        await page.evaluate("window.scrollTo(0, 0)")
    except Exception:
        pass
    # 先把窗口带回主显示器，再最大化；原生截图固定截取主显示器 1。
    await restore_browser_window(page, left=0, top=0)
    maximized = await maximize_browser_window(page)
    await page.wait_for_timeout(600)
    await asyncio.to_thread(
        capture_full_screen_with_system_clock,
        target_path,
        reveal_delay_seconds=1.5,
    )
    if not target_path.exists() or target_path.stat().st_size == 0:
        raise RuntimeError("未生成证监会电脑时间现场截图。")
    return maximized


def _json_result(record: SearchRecord) -> dict[str, Any]:
    return {
        **record.to_standard_dict(),
        "page_title": record.page_title,
        "screenshot_file": record.screenshot_file,
        "details": dict(record.extra_fields),
        "error_message": record.error_message,
    }


async def search_single_company(
    context,
    home_page,
    company_name: str,
    index: int,
    total: int,
    output_dir: Path,
) -> tuple[SearchRecord, dict[str, Any], str, bool]:
    """检索一家企业并保存网页长截图与含系统时间的整屏截图。"""
    moment = QueryMoment.now()
    page_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CSRC_OUTPUT_NAME,
    )
    clock_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CSRC_OUTPUT_NAME,
        detail="电脑时间现场",
    )
    failure_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CSRC_OUTPUT_NAME,
        detail="失败现场全页",
    )
    record = SearchRecord(
        index=index,
        site_name=CSRC_SITE_NAME,
        keyword=company_name,
        check_type=CSRC_CHECK_TYPE,
        checked_at=moment.display,
        extra_fields={
            "查询事项": CSRC_QUERY_ITEM,
            "相关结果数": "",
            "网页全页截图": "",
            "电脑时间现场截图": "",
            "电脑时间现场截图状态": "尚未生成",
            "浏览器窗口状态": "尚未调整",
            "备注": "",
        },
    )
    result_page = home_page
    evidence: list[str] = []
    stop_batch = False

    try:
        await prepare_csrc_home(home_page)
        search_input = await _find_home_search_input(home_page)
        await search_input.fill(company_name)
        pages_before = {
            candidate
            for candidate in context.pages
            if not candidate.is_closed()
        }
        home_url_before = home_page.url
        search_control = await _find_search_control(home_page, search_input)
        if search_control is not None:
            await search_control.click()
        else:
            await search_input.press("Enter")

        result_page = await _wait_for_result_page(
            context,
            home_page,
            pages_before=pages_before,
            home_url_before=home_url_before,
        )
        try:
            await result_page.wait_for_load_state(
                "domcontentloaded",
                timeout=60_000,
            )
        except Exception:
            pass
        await result_page.bring_to_front()
        state, outcome = await wait_for_stable_csrc_result(
            result_page,
            company_name,
        )
        record.page_title = await result_page.title()

        await _capture_page_with_header(
            result_page,
            page_path,
            moment=moment,
            company_name=company_name,
        )
        evidence.append(page_path.name)

        clock_error = ""
        maximized = False
        try:
            maximized = await _capture_system_clock_evidence(
                result_page,
                clock_path,
            )
            evidence.append(clock_path.name)
        except Exception as exc:
            clock_error = f"{type(exc).__name__}: {exc}"

        issues = list(outcome.issues)
        if clock_error:
            issues.append("SYSTEM_CLOCK_EVIDENCE_CAPTURE_FAILED")
        if not maximized and not clock_error:
            issues.append("BROWSER_WINDOW_MAXIMIZE_NOT_CONFIRMED")

        evidence_note = ""
        if clock_error:
            evidence_note = f"；电脑时间现场截图失败：{clock_error}"
        elif not maximized:
            evidence_note = "；Chrome 最大化状态未确认，已保存整屏现场供人工核对"

        record.screenshot_file = (
            clock_path.name if not clock_error else page_path.name
        )
        record.set_check_result(
            outcome.status,
            check_type=CSRC_CHECK_TYPE,
            query_keyword=company_name,
            result_count=outcome.result_count,
            source_url=result_page.url,
            evidence_files=evidence,
            needs_review=(
                outcome.status is CheckStatus.PENDING_MANUAL_REVIEW
            ),
            issues=issues,
            error_message=(
                outcome.detail
                if outcome.status is CheckStatus.QUERY_FAILED
                else ""
            ),
        )
        record.checked_at = moment.display
        record.set_extra(
            相关结果数=(
                outcome.result_count
                if outcome.result_count is not None
                else ""
            ),
            网页全页截图=page_path.name,
            电脑时间现场截图=(clock_path.name if not clock_error else ""),
            电脑时间现场截图状态=(
                "已保存（截屏前已将鼠标置顶并等待 macOS 菜单栏展开）"
                if not clock_error
                else f"保存失败：{clock_error}"
            ),
            浏览器窗口状态=(
                "已最大化"
                if maximized
                else (
                    "无法确认最大化，但已保存现场截图"
                    if not clock_error
                    else "无法确认"
                )
            ),
            备注=f"{outcome.detail}{evidence_note}",
            结果页状态=json.dumps(
                {
                    "url": state.get("url", ""),
                    "title": state.get("title", ""),
                    "ready_state": state.get("ready_state", ""),
                    "query_matches": bool(state.get("query_matches")),
                    "result_count": state.get("result_count"),
                    "explicit_no_hit": bool(state.get("explicit_no_hit")),
                    "manual_review_required": bool(
                        state.get("manual_review_required")
                    ),
                    "site_error": bool(state.get("site_error")),
                },
                ensure_ascii=False,
            ),
        )
        if outcome.status in {
            CheckStatus.QUERY_FAILED,
            CheckStatus.PENDING_MANUAL_REVIEW,
        }:
            stop_batch = True

        return (
            record,
            _json_result(record),
            f"【{index}/{total}】{company_name}：{outcome.status.value} - "
            f"{outcome.detail}{evidence_note}",
            stop_batch,
        )

    except Exception as exc:
        if isinstance(exc, CsrcPageStructureError):
            issue = "PAGE_STRUCTURE_CHANGED"
            stop_batch = True
        elif isinstance(exc, CsrcNavigationError):
            issue = "NAVIGATION_FAILED"
            stop_batch = True
        else:
            issue = "UNEXPECTED_ERROR"
            stop_batch = False
        try:
            if result_page is not None and not result_page.is_closed():
                await _capture_page_with_header(
                    result_page,
                    failure_path,
                    moment=moment,
                    company_name=company_name,
                )
                evidence.append(failure_path.name)
        except Exception:
            pass

        record.screenshot_file = evidence[0] if evidence else ""
        record.set_check_result(
            CheckStatus.QUERY_FAILED,
            check_type=CSRC_CHECK_TYPE,
            query_keyword=company_name,
            source_url=getattr(result_page, "url", ""),
            evidence_files=evidence,
            issues=[issue],
            error_message=str(exc),
        )
        record.checked_at = moment.display
        record.set_extra(备注=f"{type(exc).__name__}: {exc}")
        return (
            record,
            _json_result(record),
            f"【{index}/{total}】{company_name}：QUERY_FAILED - {exc}",
            stop_batch,
        )
    finally:
        if result_page is not home_page:
            try:
                if result_page is not None and not result_page.is_closed():
                    await result_page.close()
            except Exception:
                pass
        try:
            if not home_page.is_closed():
                await home_page.bring_to_front()
        except Exception:
            pass


async def run_csrc_search_batch_with_page(
    context,
    page,
    company_names_text: str,
):
    """证监会官网批量全文检索入口。"""
    company_names = parse_keywords(company_names_text)
    if not company_names:
        return None, None, None, "请输入至少一个公司名称。"

    output_dir = create_batch_output_dir(CSRC_OUTPUT_NAME)
    records: list[SearchRecord] = []
    json_results: list[dict[str, Any]] = []
    statuses: list[str] = []
    stopped = False

    for index, company_name in enumerate(company_names, start=1):
        record, json_result, status_text, stop_batch = (
            await search_single_company(
                context=context,
                home_page=page,
                company_name=company_name,
                index=index,
                total=len(company_names),
                output_dir=output_dir,
            )
        )
        records.append(record)
        json_results.append(json_result)
        statuses.append(status_text)
        if stop_batch:
            stopped = True
            break

    excel_path = write_records_to_excel(
        records,
        output_dir / "中国证监会网站检索记录.xlsx",
    )
    json_path = write_results_to_json(
        json_results,
        output_dir / "中国证监会网站检索结果.json",
    )
    zip_path = archive_output_dir(output_dir, include_root=True)
    counts = Counter(
        record.result_status.value
        for record in records
        if record.result_status is not None
    )
    stop_note = (
        "\n检测到验证、官网异常或页面结构变化，已停止剩余企业。"
        if stopped
        else ""
    )
    message = (
        "中国证监会网站批量检索完成。\n"
        f"共生成：{len(records)} 条记录\n"
        f"HIT：{counts[CheckStatus.HIT.value]} 条\n"
        f"NO_HIT：{counts[CheckStatus.NO_HIT.value]} 条\n"
        f"QUERY_FAILED：{counts[CheckStatus.QUERY_FAILED.value]} 条\n"
        "PENDING_MANUAL_REVIEW："
        f"{counts[CheckStatus.PENDING_MANUAL_REVIEW.value]} 条\n"
        f"保存目录：{output_dir}\n"
        f"压缩包：{zip_path}{stop_note}\n\n"
        + "\n".join(statuses)
    )
    return zip_path, excel_path, json_path, message
