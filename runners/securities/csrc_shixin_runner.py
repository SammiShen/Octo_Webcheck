"""中国证监会证券期货市场失信记录查询与证据留存。"""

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
from urllib.parse import parse_qs, urlparse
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


CSRC_DISHONEST_URL = "https://neris.csrc.gov.cn/shixinchaxun/"
CSRC_DISHONEST_HOST = "neris.csrc.gov.cn"
CSRC_DISHONEST_RESULT_PATH = "/shixinchaxun/searchResult"
CSRC_DISHONEST_SITE_NAME = "中国证监会证券期货市场失信记录查询平台"
CSRC_DISHONEST_OUTPUT_NAME = "证监会失信记录查询"
CSRC_DISHONEST_CHECK_TYPE = "csrc.securities_futures_dishonesty"
CSRC_DISHONEST_QUERY_ITEM = "证券期货市场失信记录查询"

CSRC_DISHONEST_MANUAL_TIMEOUT_MS = 300_000
CSRC_DISHONEST_RESULT_TIMEOUT_MS = 60_000
CSRC_DISHONEST_POLL_MS = 500
CSRC_DISHONEST_STABILITY_REQUIRED_POLLS = 3

CSRC_DISHONEST_SITE_ERROR_MARKERS = (
    "系统繁忙",
    "服务异常",
    "请求失败",
    "页面加载失败",
    "暂时无法访问",
    "网络异常",
)
CSRC_DISHONEST_CAPTCHA_MARKERS = (
    "请完成安全验证",
    "安全验证",
    "完成验证",
)
CSRC_DISHONEST_NO_HIT_TEXT = "无符合条件记录"


class CsrcDishonestError(RuntimeError):
    """证监会失信查询模块基础异常。"""


class CsrcDishonestPageStructureError(CsrcDishonestError):
    """官网必要控件或结果结构无法可靠识别。"""


class CsrcDishonestNavigationError(CsrcDishonestError):
    """首页或结果页未在限定时间内完成跳转。"""


class CsrcDishonestManualTimeout(CsrcDishonestError):
    """人工验证码在限定时间内未完成。"""

    def __init__(self, message: str, *, captcha_seen: bool):
        super().__init__(message)
        self.captcha_seen = captcha_seen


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
class CsrcDishonestOutcome:
    status: CheckStatus
    result_count: int | None
    detail: str
    issues: tuple[str, ...] = ()


def normalize_csrc_dishonest_text(value: str) -> str:
    """统一全角字符和所有空白，供名称及页面状态核对。"""
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", "", normalized).strip()


def is_csrc_dishonest_url(url: str) -> bool:
    """仅接受失信查询平台自己的 HTTPS 官方域名。"""
    try:
        parsed = urlparse(str(url))
    except Exception:
        return False
    return (
        parsed.scheme.lower() == "https"
        and (parsed.hostname or "").lower().rstrip(".")
        == CSRC_DISHONEST_HOST
        and (
            parsed.path == "/shixinchaxun"
            or parsed.path.startswith("/shixinchaxun/")
        )
    )


def is_csrc_dishonest_result_url(
    url: str,
    company_name: str | None = None,
) -> bool:
    """核对结果页路径，并可进一步核对 URL 中的完整企业名称。"""
    if not is_csrc_dishonest_url(url):
        return False
    parsed = urlparse(str(url))
    if parsed.path.rstrip("/") != CSRC_DISHONEST_RESULT_PATH:
        return False
    if company_name is None:
        return True
    query_name = (parse_qs(parsed.query).get("obj_name") or [""])[0]
    return (
        normalize_csrc_dishonest_text(query_name)
        == normalize_csrc_dishonest_text(company_name)
    )


def parse_csrc_dishonest_result_total(text: str) -> int | None:
    """读取分页器中的“共 N 条”等结果总数。"""
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    for pattern in (
        r"共\s*([0-9][0-9,，]*)\s*条",
        r"总计\s*([0-9][0-9,，]*)\s*条",
    ):
        match = re.search(pattern, normalized)
        if not match:
            continue
        digits = match.group(1).replace(",", "").replace("，", "")
        try:
            return int(digits)
        except ValueError:
            continue
    return None


def classify_csrc_dishonest_result_state(
    state: dict[str, Any],
) -> CsrcDishonestOutcome | None:
    """将稳定结果快照映射为标准状态；仍在加载或验证时返回 ``None``。"""
    if not state.get("official_domain"):
        return CsrcDishonestOutcome(
            CheckStatus.QUERY_FAILED,
            None,
            "当前页面不属于 neris.csrc.gov.cn 官方失信查询平台。",
            ("UNEXPECTED_RESULT_DOMAIN",),
        )

    if state.get("site_error"):
        return CsrcDishonestOutcome(
            CheckStatus.QUERY_FAILED,
            None,
            "官网返回系统繁忙、网络异常或服务异常提示。",
            ("SITE_ERROR",),
        )

    # 验证码由用户在 Chrome 中完成。弹层未消失、结果页未到达、关键词未
    # 回显或表格仍在加载时，Octo 只等待，绝不提前解析为业务结论。
    if (
        state.get("captcha_visible")
        or state.get("loading_visible")
        or not state.get("result_page")
        or not state.get("query_matches")
    ):
        return None

    if state.get("explicit_no_hit"):
        return CsrcDishonestOutcome(
            CheckStatus.NO_HIT,
            0,
            "官网明确显示“无符合条件记录”。",
        )

    exact_match_count = int(state.get("exact_match_count") or 0)
    displayed_total = state.get("displayed_total")
    if exact_match_count > 0:
        total_note = (
            f"，官网分页器显示共 {displayed_total} 条"
            if isinstance(displayed_total, int)
            else ""
        )
        return CsrcDishonestOutcome(
            CheckStatus.HIT,
            exact_match_count,
            f"当前结果页识别到 {exact_match_count} 条完整名称匹配记录"
            f"{total_note}。",
        )

    result_row_count = int(state.get("result_row_count") or 0)
    if result_row_count > 0:
        return CsrcDishonestOutcome(
            CheckStatus.PENDING_MANUAL_REVIEW,
            None,
            "结果页存在记录，但当前页没有与输入企业完整名称一致的主体。",
            ("NON_EXACT_RESULTS_ONLY",),
        )

    if isinstance(displayed_total, int) and displayed_total > 0:
        return CsrcDishonestOutcome(
            CheckStatus.PENDING_MANUAL_REVIEW,
            None,
            "官网显示存在结果，但结果行结构未能可靠读取。",
            ("RESULT_ROWS_NOT_IDENTIFIED",),
        )

    return None


async def _find_name_input(page):
    """依据官方标签和占位文字唯一识别企业名称输入框。"""
    marker = f"octo-csrc-dishonest-name-{uuid4().hex}"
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
            const candidates = Array.from(document.querySelectorAll("input"))
                .filter(visible)
                .filter((input) => {
                    const type = (input.type || "text").toLowerCase();
                    return ["text", "search", ""].includes(type);
                })
                .map((input, index) => {
                    const container = input.closest(
                        ".ivu-form-item, .form-item, [class*='FormItem']"
                    );
                    const placeholder = input.placeholder || "";
                    const context = [
                        placeholder,
                        input.getAttribute("aria-label") || "",
                        input.name || "",
                        input.id || "",
                        container ? (container.innerText || "") : "",
                    ].join(" ");
                    let score = 0;
                    if (placeholder.includes("必须填写姓名或名称")) score += 240;
                    if (context.includes("违法违规失信者姓名/名称")) score += 180;
                    if (/姓名|名称/.test(context)) score += 60;
                    if (/身份证|统一社会信用代码/.test(placeholder)) score -= 260;
                    return {input, index, score};
                })
                .sort((a, b) => b.score - a.score || a.index - b.index);

            if (!candidates.length || candidates[0].score < 180) {
                return {selected: false, candidate_count: candidates.length};
            }
            const topScore = candidates[0].score;
            const tied = candidates.filter((item) => item.score === topScore);
            if (tied.length !== 1) {
                return {
                    selected: false,
                    candidate_count: candidates.length,
                    tied_count: tied.length,
                    top_score: topScore,
                };
            }
            candidates[0].input.setAttribute(
                "data-octo-csrc-dishonest-name",
                marker
            );
            return {
                selected: true,
                candidate_count: candidates.length,
                top_score: topScore,
            };
        }
        """,
        marker,
    )
    if not snapshot.get("selected"):
        raise CsrcDishonestPageStructureError(
            "失信查询首页未找到唯一的企业名称输入框。"
        )
    locator = page.locator(
        f'[data-octo-csrc-dishonest-name="{marker}"]'
    )
    if await locator.count() != 1 or not await locator.is_visible():
        raise CsrcDishonestPageStructureError(
            "失信查询企业名称输入框在定位后已失效。"
        )
    return locator


async def _clear_optional_identity_input(page) -> None:
    """确保可选身份证号/统一社会信用代码输入框保持为空。"""
    candidates = page.locator(
        'input[placeholder*="需要填写完整"], '
        'input[aria-label*="统一社会信用代码"]'
    )
    for index in range(await candidates.count()):
        candidate = candidates.nth(index)
        try:
            if await candidate.is_visible():
                await candidate.fill("")
        except Exception:
            continue


async def _find_search_control(page, name_input):
    """识别企业名称表单中的官方“搜索”控件。"""
    direct = page.locator(".searchBtn")
    visible_direct = []
    for index in range(await direct.count()):
        candidate = direct.nth(index)
        try:
            if (
                await candidate.is_visible()
                and normalize_csrc_dishonest_text(
                    await candidate.inner_text()
                )
                == "搜索"
            ):
                visible_direct.append(candidate)
        except Exception:
            continue
    if len(visible_direct) == 1:
        return visible_direct[0]

    input_box = await name_input.bounding_box()
    if not input_box:
        raise CsrcDishonestPageStructureError(
            "无法读取企业名称输入框位置。"
        )

    controls = page.locator(
        "button, input[type='submit'], input[type='image'], "
        "[role='button'], a, .cs-demo-page-item, .cs_otherbutton2"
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
            text = normalize_csrc_dishonest_text(
                await control.inner_text()
            )
            if text != "搜索":
                continue
            vertical_gap = box["y"] - (
                input_box["y"] + input_box["height"]
            )
            horizontal_distance = abs(
                (box["x"] + box["width"] / 2)
                - (input_box["x"] + input_box["width"] / 2)
            )
            if vertical_gap < -80 or vertical_gap > 280:
                continue
            score = 300 - abs(vertical_gap) - horizontal_distance / 4
            candidates.append((score, control))
        except Exception:
            continue

    if not candidates:
        raise CsrcDishonestPageStructureError(
            "企业名称输入框附近未找到“搜索”控件。"
        )
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


async def prepare_csrc_dishonest_home(page) -> None:
    """进入官方首页并确认名称输入框可用。"""
    await page.bring_to_front()
    response = await page.goto(
        CSRC_DISHONEST_URL,
        wait_until="domcontentloaded",
        timeout=60_000,
    )
    if response is not None and response.status >= 400:
        raise CsrcDishonestNavigationError(
            f"失信查询首页返回 HTTP {response.status}。"
        )
    await page.wait_for_timeout(1_000)
    if not is_csrc_dishonest_url(page.url):
        raise CsrcDishonestNavigationError(
            f"失信查询首页跳转到非预期域名：{page.url}"
        )
    await _find_name_input(page)


async def inspect_csrc_dishonest_manual_state(page) -> dict[str, Any]:
    """读取首页验证码是否真实可见；不识别或提交验证码内容。"""
    snapshot = await page.evaluate(
        """
        () => {
            const visible = (element) => {
                const rect = element.getBoundingClientRect();
                const style = window.getComputedStyle(element);
                return rect.width > 0 && rect.height > 0 &&
                    style.display !== "none" && style.visibility !== "hidden" &&
                    Number(style.opacity || 1) > 0;
            };
            const overlays = Array.from(document.querySelectorAll(
                ".verifybox, .verifybox-bottom, [class*='verifybox'], " +
                "[class*='captcha'], [role='dialog']"
            )).filter(visible);
            const overlayText = overlays
                .map((element) => (element.innerText || "").trim())
                .filter(Boolean)
                .join("\\n");
            return {
                overlay_count: overlays.length,
                overlay_text: overlayText.slice(0, 12000),
                body_text: (document.body?.innerText || "").slice(0, 20000),
                title: document.title || "",
            };
        }
        """
    )
    overlay_text = str(snapshot.get("overlay_text") or "")
    body_text = str(snapshot.get("body_text") or "")
    marker_visible = any(
        marker in overlay_text for marker in CSRC_DISHONEST_CAPTCHA_MARKERS
    )
    captcha_visible = bool(snapshot.get("overlay_count")) and (
        marker_visible or "验证" in overlay_text
    )
    if not captcha_visible and any(
        marker in body_text for marker in CSRC_DISHONEST_CAPTCHA_MARKERS
    ):
        # 页面底层可能包含隐藏的 Verify 组件；只有首页没有结果页且验证码
        # 文案位于可见正文时，才把它当作人工接管状态。
        captcha_visible = not is_csrc_dishonest_result_url(page.url)
    return {
        **snapshot,
        "url": page.url,
        "captcha_visible": captcha_visible,
    }


async def _wait_for_user_verification_and_result(
    context,
    home_page,
    company_name: str,
    *,
    pages_before: set[Any],
    home_url_before: str,
    timeout_ms: int = CSRC_DISHONEST_MANUAL_TIMEOUT_MS,
) -> tuple[Any, bool]:
    """等待用户完成验证码，并在当前企业结果页出现后自动续跑。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_ms / 1_000
    captcha_seen = False
    last_unmatched_result_url = ""

    while loop.time() < deadline:
        if not home_page.is_closed():
            try:
                manual_state = await inspect_csrc_dishonest_manual_state(
                    home_page
                )
                captcha_seen = captcha_seen or bool(
                    manual_state.get("captcha_visible")
                )
            except Exception:
                pass

        pages = [
            page
            for page in context.pages
            if not page.is_closed()
        ]
        new_pages = [page for page in pages if page not in pages_before]
        ordered_candidates = list(reversed(new_pages))
        if home_page in pages and (
            home_page.url != home_url_before
            or is_csrc_dishonest_result_url(home_page.url)
        ):
            ordered_candidates.append(home_page)

        for candidate in ordered_candidates:
            if not is_csrc_dishonest_result_url(candidate.url):
                continue
            if not is_csrc_dishonest_result_url(
                candidate.url,
                company_name,
            ):
                last_unmatched_result_url = candidate.url
                continue
            try:
                await candidate.wait_for_load_state(
                    "domcontentloaded",
                    timeout=3_000,
                )
            except Exception:
                pass
            await candidate.bring_to_front()
            return candidate, captcha_seen

        if not home_page.is_closed():
            await home_page.wait_for_timeout(CSRC_DISHONEST_POLL_MS)
        else:
            await asyncio.sleep(CSRC_DISHONEST_POLL_MS / 1_000)

    mismatch_note = (
        f"；最后检测到的其他结果页为 {last_unmatched_result_url}"
        if last_unmatched_result_url
        else ""
    )
    raise CsrcDishonestManualTimeout(
        "在 5 分钟内未检测到验证码通过后的当前企业结果页"
        f"{mismatch_note}。",
        captcha_seen=captcha_seen,
    )


async def inspect_csrc_dishonest_result_state(
    page,
    company_name: str,
) -> dict[str, Any]:
    """读取结果页状态、可见表格行和完整名称匹配情况。"""
    snapshot = await page.evaluate(
        """
        () => {
            const visible = (element) => {
                const rect = element.getBoundingClientRect();
                const style = window.getComputedStyle(element);
                return rect.width > 0 && rect.height > 0 &&
                    style.display !== "none" && style.visibility !== "hidden" &&
                    Number(style.opacity || 1) > 0;
            };
            const bodyText = (document.body?.innerText || "").trim();
            const inputs = Array.from(document.querySelectorAll("input"))
                .filter(visible)
                .map((input) => ({
                    value: (input.value || "").trim(),
                    placeholder: (input.placeholder || "").trim(),
                }));
            const overlayElements = Array.from(document.querySelectorAll(
                ".verifybox, .verifybox-bottom, [class*='verifybox'], " +
                "[class*='captcha'], [role='dialog']"
            )).filter(visible);
            const overlayText = overlayElements
                .map((element) => (element.innerText || "").trim())
                .filter(Boolean)
                .join("\\n");
            const loadingElements = Array.from(document.querySelectorAll(
                ".ivu-spin-fix, .ivu-spin, [class*='loading']"
            )).filter(visible);
            const noHitElements = Array.from(document.querySelectorAll(
                ".noData, [class*='noData'], [class*='no-data']"
            )).filter(visible);
            const rows = Array.from(document.querySelectorAll(
                ".resultBox table tbody tr, .ivu-table-tbody tr"
            ))
                .filter(visible)
                .map((row) => Array.from(row.querySelectorAll("td"))
                    .map((cell) => (cell.innerText || "").trim())
                    .filter(Boolean))
                .filter((cells) => cells.length >= 2);
            const totalTexts = Array.from(document.querySelectorAll(
                ".ivu-page-total, [class*='page-total'], " +
                ".resultBox [class*='total']"
            ))
                .filter(visible)
                .map((element) => (element.innerText || "").trim())
                .filter(Boolean);
            return {
                body_text: bodyText.slice(0, 60000),
                inputs,
                overlay_count: overlayElements.length,
                overlay_text: overlayText.slice(0, 12000),
                loading_count: loadingElements.length,
                no_hit_texts: noHitElements.map(
                    (element) => (element.innerText || "").trim()
                ),
                rows,
                total_texts: totalTexts,
                title: document.title || "",
                ready_state: document.readyState,
            };
        }
        """
    )

    normalized_company = normalize_csrc_dishonest_text(company_name)
    input_matches = any(
        normalize_csrc_dishonest_text(item.get("value", ""))
        == normalized_company
        and (
            "姓名或名称" in str(item.get("placeholder") or "")
            or "姓名/名称" in str(item.get("placeholder") or "")
        )
        for item in snapshot.get("inputs") or []
    )
    url_matches = is_csrc_dishonest_result_url(page.url, company_name)

    unique_rows: list[list[str]] = []
    seen_rows: set[tuple[str, ...]] = set()
    for raw_cells in snapshot.get("rows") or []:
        cells = [str(cell).strip() for cell in raw_cells if str(cell).strip()]
        signature = tuple(
            normalize_csrc_dishonest_text(cell) for cell in cells
        )
        if not signature or signature in seen_rows:
            continue
        seen_rows.add(signature)
        unique_rows.append(cells)

    matched_rows = [
        row
        for row in unique_rows
        if row
        and normalize_csrc_dishonest_text(row[0]) == normalized_company
    ]
    body_text = str(snapshot.get("body_text") or "")
    overlay_text = str(snapshot.get("overlay_text") or "")
    captcha_visible = bool(snapshot.get("overlay_count")) and any(
        marker in overlay_text for marker in CSRC_DISHONEST_CAPTCHA_MARKERS
    )
    explicit_no_hit = any(
        CSRC_DISHONEST_NO_HIT_TEXT
        in normalize_csrc_dishonest_text(text)
        for text in snapshot.get("no_hit_texts") or []
    )
    total_sources = list(snapshot.get("total_texts") or []) + [body_text]
    displayed_total = next(
        (
            total
            for total in (
                parse_csrc_dishonest_result_total(text)
                for text in total_sources
            )
            if total is not None
        ),
        None,
    )
    site_error = (
        not unique_rows
        and not explicit_no_hit
        and any(
            marker in body_text
            for marker in CSRC_DISHONEST_SITE_ERROR_MARKERS
        )
    )
    result_page = is_csrc_dishonest_result_url(page.url)
    state = {
        **snapshot,
        "url": page.url,
        "official_domain": is_csrc_dishonest_url(page.url),
        "result_page": result_page,
        "query_matches": bool(input_matches or url_matches),
        "captcha_visible": captcha_visible,
        "loading_visible": bool(snapshot.get("loading_count")),
        "explicit_no_hit": explicit_no_hit,
        "displayed_total": displayed_total,
        "result_rows": unique_rows,
        "result_row_count": len(unique_rows),
        "exact_match_count": len(matched_rows),
        "matched_rows": matched_rows,
        "site_error": site_error,
    }
    state["signature"] = json.dumps(
        {
            "url": page.url,
            "query_matches": state["query_matches"],
            "captcha": captcha_visible,
            "loading": state["loading_visible"],
            "no_hit": explicit_no_hit,
            "displayed_total": displayed_total,
            "rows": unique_rows,
            "site_error": site_error,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return state


async def wait_for_stable_csrc_dishonest_result(
    page,
    company_name: str,
    timeout_ms: int = CSRC_DISHONEST_RESULT_TIMEOUT_MS,
) -> tuple[dict[str, Any], CsrcDishonestOutcome]:
    """连续三次读取相同终态后才允许判定和截图。"""
    max_polls = max(
        CSRC_DISHONEST_STABILITY_REQUIRED_POLLS,
        timeout_ms // CSRC_DISHONEST_POLL_MS,
    )
    previous_signature = None
    stable_polls = 0
    last_state: dict[str, Any] = {}

    for _ in range(max_polls):
        last_state = await inspect_csrc_dishonest_result_state(
            page,
            company_name,
        )
        outcome = classify_csrc_dishonest_result_state(last_state)
        signature = last_state.get("signature") if outcome is not None else None

        if signature is not None:
            if signature == previous_signature:
                stable_polls += 1
            else:
                stable_polls = 1
        else:
            stable_polls = 0

        if (
            outcome is not None
            and stable_polls >= CSRC_DISHONEST_STABILITY_REQUIRED_POLLS
        ):
            return last_state, outcome

        previous_signature = signature
        await page.wait_for_timeout(CSRC_DISHONEST_POLL_MS)

    return last_state, CsrcDishonestOutcome(
        CheckStatus.QUERY_FAILED,
        None,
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
            query_item=CSRC_DISHONEST_QUERY_ITEM,
            company_name=company_name,
            query_time=moment.display,
            source_url=page.url,
            output_path=target_path,
        )
    finally:
        raw_path.unlink(missing_ok=True)


async def _capture_system_clock_evidence(
    page,
    target_path: Path,
    *,
    reposition_window: bool = True,
) -> bool:
    """保存含系统时间的整屏现场；异常留痕可保持窗口原状。"""
    await page.bring_to_front()
    maximized = False
    if reposition_window:
        try:
            await page.evaluate("window.scrollTo(0, 0)")
        except Exception:
            pass
        await restore_browser_window(page, left=0, top=0)
        maximized = await maximize_browser_window(page)
    await page.wait_for_timeout(600)
    await asyncio.to_thread(
        capture_full_screen_with_system_clock,
        target_path,
        reveal_delay_seconds=1.5,
    )
    if not target_path.exists() or target_path.stat().st_size == 0:
        raise RuntimeError("未生成证监会失信查询电脑时间现场截图。")
    return maximized


def _json_result(record: SearchRecord) -> dict[str, Any]:
    return {
        **record.to_standard_dict(),
        "page_title": record.page_title,
        "screenshot_file": record.screenshot_file,
        "details": dict(record.extra_fields),
        "error_message": record.error_message,
    }


async def _capture_failure_evidence(
    page,
    *,
    page_path: Path,
    clock_path: Path,
    moment: QueryMoment,
    company_name: str,
) -> tuple[list[str], str, bool]:
    evidence: list[str] = []
    clock_error = ""
    maximized = False
    if page is None or page.is_closed():
        return evidence, "页面已关闭，无法保存电脑时间现场。", maximized
    try:
        await _capture_page_with_header(
            page,
            page_path,
            moment=moment,
            company_name=company_name,
        )
        evidence.append(page_path.name)
    except Exception:
        pass
    try:
        maximized = await _capture_system_clock_evidence(
            page,
            clock_path,
            reposition_window=False,
        )
        evidence.append(clock_path.name)
    except Exception as exc:
        clock_error = f"{type(exc).__name__}: {exc}"
    return evidence, clock_error, maximized


async def search_single_csrc_dishonest_company(
    context,
    home_page,
    company_name: str,
    index: int,
    total: int,
    output_dir: Path,
) -> tuple[SearchRecord, dict[str, Any], str, bool]:
    """查询一家企业，等待人工验证码后自动续跑并保存两类截图。"""
    moment = QueryMoment.now()
    page_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CSRC_DISHONEST_OUTPUT_NAME,
    )
    clock_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CSRC_DISHONEST_OUTPUT_NAME,
        detail="电脑时间现场",
    )
    review_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CSRC_DISHONEST_OUTPUT_NAME,
        detail="待人工复核现场全页",
    )
    review_clock_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CSRC_DISHONEST_OUTPUT_NAME,
        detail="待人工复核电脑时间现场",
    )
    record = SearchRecord(
        index=index,
        site_name=CSRC_DISHONEST_SITE_NAME,
        keyword=company_name,
        check_type=CSRC_DISHONEST_CHECK_TYPE,
        checked_at=moment.display,
        extra_fields={
            "查询事项": CSRC_DISHONEST_QUERY_ITEM,
            "官网显示结果总数": "",
            "当前页完整名称匹配数": "",
            "人工验证码状态": "等待查询",
            "网页全页截图": "",
            "电脑时间现场截图": "",
            "电脑时间现场截图状态": "尚未生成",
            "浏览器窗口状态": "尚未调整",
            "结果行摘要": "[]",
            "备注": "",
        },
    )
    result_page = home_page
    captcha_seen = False

    try:
        await prepare_csrc_dishonest_home(home_page)
        name_input = await _find_name_input(home_page)
        await _clear_optional_identity_input(home_page)
        await name_input.fill(company_name)
        pages_before = {
            candidate
            for candidate in context.pages
            if not candidate.is_closed()
        }
        home_url_before = home_page.url
        search_control = await _find_search_control(home_page, name_input)
        await search_control.click()

        result_page, captcha_seen = (
            await _wait_for_user_verification_and_result(
                context,
                home_page,
                company_name,
                pages_before=pages_before,
                home_url_before=home_url_before,
            )
        )
        state, outcome = await wait_for_stable_csrc_dishonest_result(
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
        evidence = [page_path.name]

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
        if captcha_seen:
            issues.append("CAPTCHA_MANUALLY_COMPLETED")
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
            check_type=CSRC_DISHONEST_CHECK_TYPE,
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
            官网显示结果总数=(
                state.get("displayed_total")
                if state.get("displayed_total") is not None
                else ""
            ),
            当前页完整名称匹配数=int(
                state.get("exact_match_count") or 0
            ),
            人工验证码状态=(
                "人工完成后，Octo 检测到当前企业结果页并自动继续"
                if captcha_seen
                else "未检测到验证码或验证已快速完成"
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
            结果行摘要=json.dumps(
                state.get("result_rows") or [],
                ensure_ascii=False,
            ),
            备注=f"{outcome.detail}{evidence_note}",
        )
        stop_batch = outcome.status in {
            CheckStatus.QUERY_FAILED,
            CheckStatus.PENDING_MANUAL_REVIEW,
        }
        return (
            record,
            _json_result(record),
            f"【{index}/{total}】{company_name}：{outcome.status.value} - "
            f"{outcome.detail}{evidence_note}",
            stop_batch,
        )

    except Exception as exc:
        if isinstance(exc, CsrcDishonestManualTimeout):
            result_status = CheckStatus.PENDING_MANUAL_REVIEW
            issue = "CAPTCHA_MANUAL_TIMEOUT"
            captcha_seen = captcha_seen or exc.captcha_seen
            manual_status = (
                "已出现验证码，但 5 分钟内未检测到当前企业结果页"
                if captcha_seen
                else "5 分钟内未检测到当前企业结果页"
            )
        elif isinstance(exc, CsrcDishonestPageStructureError):
            result_status = CheckStatus.QUERY_FAILED
            issue = "PAGE_STRUCTURE_CHANGED"
            manual_status = "未进入或未完成验证码等待阶段"
        elif isinstance(exc, CsrcDishonestNavigationError):
            result_status = CheckStatus.QUERY_FAILED
            issue = "NAVIGATION_FAILED"
            manual_status = "未进入或未完成验证码等待阶段"
        else:
            result_status = CheckStatus.QUERY_FAILED
            issue = "UNEXPECTED_ERROR"
            manual_status = (
                "验证码完成后的自动续跑发生异常"
                if captcha_seen
                else "未检测到已完成的验证码流程"
            )

        evidence, clock_error, maximized = await _capture_failure_evidence(
            result_page,
            page_path=review_path,
            clock_path=review_clock_path,
            moment=moment,
            company_name=company_name,
        )
        issues = [issue]
        if clock_error:
            issues.append("SYSTEM_CLOCK_EVIDENCE_CAPTURE_FAILED")

        record.screenshot_file = evidence[-1] if evidence else ""
        record.set_check_result(
            result_status,
            check_type=CSRC_DISHONEST_CHECK_TYPE,
            query_keyword=company_name,
            source_url=getattr(result_page, "url", ""),
            evidence_files=evidence,
            needs_review=(
                result_status is CheckStatus.PENDING_MANUAL_REVIEW
            ),
            issues=issues,
            error_message=(
                str(exc)
                if result_status is CheckStatus.QUERY_FAILED
                else ""
            ),
        )
        record.checked_at = moment.display
        try:
            if result_page is not None and not result_page.is_closed():
                record.page_title = await result_page.title()
        except Exception:
            pass
        record.set_extra(
            人工验证码状态=manual_status,
            网页全页截图=(review_path.name if review_path.name in evidence else ""),
            电脑时间现场截图=(
                review_clock_path.name
                if review_clock_path.name in evidence
                else ""
            ),
            电脑时间现场截图状态=(
                "已保存待复核现场"
                if review_clock_path.name in evidence
                else f"保存失败：{clock_error}"
            ),
            浏览器窗口状态=(
                "保留异常发生时的窗口大小和位置"
                if not clock_error
                else "无法确认"
            ),
            备注=f"{type(exc).__name__}: {exc}",
        )
        return (
            record,
            _json_result(record),
            f"【{index}/{total}】{company_name}：{result_status.value} - {exc}",
            True,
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


async def run_csrc_dishonest_batch_with_page(
    context,
    page,
    company_names_text: str,
):
    """证监会证券期货市场失信记录批量查询入口。"""
    company_names = parse_keywords(company_names_text)
    if not company_names:
        return None, None, None, "请输入至少一个公司名称。"

    output_dir = create_batch_output_dir(CSRC_DISHONEST_OUTPUT_NAME)
    records: list[SearchRecord] = []
    json_results: list[dict[str, Any]] = []
    statuses: list[str] = []
    stopped = False

    for index, company_name in enumerate(company_names, start=1):
        record, json_result, status_text, stop_batch = (
            await search_single_csrc_dishonest_company(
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
        output_dir / "证监会证券期货市场失信记录查询台账.xlsx",
    )
    json_path = write_results_to_json(
        json_results,
        output_dir / "证监会证券期货市场失信记录查询结果.json",
    )
    zip_path = archive_output_dir(output_dir, include_root=True)
    counts = Counter(
        record.result_status.value
        for record in records
        if record.result_status is not None
    )
    stop_note = (
        "\n检测到验证码超时、官网异常或结果不能可靠归属于当前企业，"
        "已停止剩余企业。"
        if stopped
        else ""
    )
    message = (
        "中国证监会—证券期货市场失信记录批量查询完成。\n"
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
