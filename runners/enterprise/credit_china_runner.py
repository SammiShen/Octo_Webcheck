"""信用中国查询事项的共享实现。

“严重失信主体名单查询”和“政府采购严重违法失信行为记录名单”在界面与
输出层作为两个独立模块运行；底层复用合规的导航、验证码人工接管、截图和
标准结果机制。验证码不会被识别、填写或绕过。
"""

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from runners.common.browser_manager import restore_browser_window
from runners.common.output_manager import (
    archive_output_dir,
    create_batch_output_dir,
    write_records_to_excel,
)
from runners.common.result_model import CheckStatus, SearchRecord
from runners.common.runner_utils import (
    company_screenshot_filename,
    parse_keywords,
)
from runners.common.screenshot_manager import (
    capture_full_screen_with_system_clock,
    capture_page_screenshot,
)
from site_registry import (
    DISHONEST_JUDGMENT_DEBTORS,
    EXECUTION_DISCLOSURE_TASK,
    GOVERNMENT_PROCUREMENT_BLACKLIST,
    SERIOUS_DISHONEST_ENTITIES,
    build_query_plan,
    normalize_credit_china_checks,
)


CREDIT_CHINA_HOME_URL = "https://www.creditchina.gov.cn/"
CREDIT_CHINA_URL = (
    "https://www.creditchina.gov.cn/"
    "xinxigongshi/shixinheimingdan/"
)
CREDIT_CHINA_PUBLICITY_URL = (
    "https://www.creditchina.gov.cn/xinxigongshi/"
)
CREDIT_CHINA_SITE_NAME = "信用中国"
CREDIT_CHINA_OUTPUT_NAME = "信用中国"
SERIOUS_DISHONEST_LABEL = "严重失信主体名单查询"
GOVERNMENT_PROCUREMENT_LABEL = "政府采购严重违法失信行为记录名单"
GOVERNMENT_PROCUREMENT_URL = (
    "https://www.creditchina.gov.cn/zhuanxiangchaxun/"
    "zhengfucaigouyanzhongweifashixinmingdan/"
)
NO_HIT_TEXT = "很抱歉，没有找到您搜索的数据"

PAGE_ROOT_SELECTOR = "#blackNameList"
SEARCH_INPUT_SELECTOR = (
    "#blackNameList .jingquesearch-box .searchBox input[type='text']"
)
SEARCH_BUTTON_SELECTOR = (
    "#blackNameList .jingquesearch-box .infoCheckBtn"
)
RESULT_BOX_SELECTOR = "#blackNameList .jingqueresult-box"
GOVERNMENT_PROCUREMENT_ROOT_SELECTOR = "#govPurchaseCheck"
GOVERNMENT_PROCUREMENT_SEARCH_INPUT_SELECTOR = (
    "#govPurchaseCheck .jingquesearch-box .searchBox input[type='text']"
)
GOVERNMENT_PROCUREMENT_SEARCH_BUTTON_SELECTOR = (
    "#govPurchaseCheck .jingquesearch-box .infoCheckBtn"
)
GOVERNMENT_PROCUREMENT_RESULT_BOX_SELECTOR = (
    "#govPurchaseCheck .jingqueresult-box"
)
CAPTCHA_INPUT_SELECTOR = "#vcode"
CAPTCHA_POPUP_SELECTOR = ".vcodepop"

RESULT_TIMEOUT_MS = 45_000
RESULT_POLL_MS = 400
RESULT_STABLE_POLLS = 3
MANUAL_CAPTCHA_TIMEOUT_MS = 300_000
ManualCaptchaHandler = Callable[[str, int, int], Awaitable[bool]]


class CreditChinaPageStructureError(RuntimeError):
    """信用中国页面结构与已确认页面不一致。"""


class CreditChinaNavigationError(RuntimeError):
    """信用中国页面未能正常加载。"""


@dataclass(frozen=True)
class QueryOutcome:
    status: CheckStatus
    result_count: int | None = None
    issues: tuple[str, ...] = ()
    detail: str = ""


async def export_government_procurement_dom_diagnostic(page) -> Path:
    """导出公开页面的只读结构证据，不包含 Cookie 或浏览器存储。"""
    diagnostic = await page.evaluate(
        r"""
        () => {
            const normalize = (value) => (value || "")
                .replace(/\s+/g, " ").trim();
            const visible = (element) => Boolean(
                element && (
                    element.offsetWidth || element.offsetHeight ||
                    element.getClientRects().length
                )
            );
            const rectangle = (element) => {
                const box = element.getBoundingClientRect();
                return {
                    x: Math.round(box.x),
                    y: Math.round(box.y),
                    width: Math.round(box.width),
                    height: Math.round(box.height),
                    right: Math.round(box.right),
                    bottom: Math.round(box.bottom)
                };
            };
            const describe = (element) => {
                const before = getComputedStyle(element, "::before").content;
                const after = getComputedStyle(element, "::after").content;
                return {
                    tag: element.tagName,
                    id: element.id || "",
                    class: typeof element.className === "string"
                        ? element.className : "",
                    role: element.getAttribute("role") || "",
                    type: element.getAttribute("type") || "",
                    name: element.getAttribute("name") || "",
                    placeholder: element.getAttribute("placeholder") || "",
                    value: "value" in element
                        ? normalize(String(element.value || "")) : "",
                    text: normalize(element.innerText || element.textContent),
                    aria_label: element.getAttribute("aria-label") || "",
                    title: element.getAttribute("title") || "",
                    href: element.getAttribute("href") || "",
                    onclick: element.getAttribute("onclick") || "",
                    before_content: before && before !== "none" ? before : "",
                    after_content: after && after !== "none" ? after : "",
                    rect: rectangle(element),
                    outer_html: element.outerHTML.slice(0, 2000)
                };
            };
            const all = Array.from(document.querySelectorAll("body *"));
            const inputs = Array.from(document.querySelectorAll("input"))
                .filter(visible);
            const targetInputs = inputs.filter((element) => {
                const placeholder = normalize(
                    element.getAttribute("placeholder")
                );
                return placeholder.includes("主体名称") ||
                    placeholder.includes("社会信用代码");
            });

            const targets = targetInputs.map((input) => {
                const inputBox = input.getBoundingClientRect();
                const nearby = all.filter((element) => {
                    if (!visible(element) || element === input) return false;
                    const box = element.getBoundingClientRect();
                    const verticalDistance = Math.abs(
                        box.top + box.height / 2 -
                        (inputBox.top + inputBox.height / 2)
                    );
                    return verticalDistance <= 120 &&
                        box.right >= inputBox.left - 80 &&
                        box.left <= inputBox.right + 420;
                }).map((element) => {
                    const item = describe(element);
                    const box = element.getBoundingClientRect();
                    item.distance = Math.round(
                        Math.abs(
                            box.top + box.height / 2 -
                            (inputBox.top + inputBox.height / 2)
                        ) * 10 +
                        Math.abs(
                            box.left + box.width / 2 -
                            (inputBox.left + inputBox.width / 2)
                        )
                    );
                    return item;
                }).sort((left, right) => left.distance - right.distance)
                    .slice(0, 30);

                const ancestors = [];
                let current = input.parentElement;
                for (let depth = 0; current && depth < 7; depth += 1) {
                    ancestors.push(describe(current));
                    current = current.parentElement;
                }
                return {
                    input: describe(input),
                    ancestors,
                    nearby
                };
            });

            const headings = all.filter((element) => visible(element) && (
                normalize(element.innerText || element.textContent) ===
                    "政府采购严重违法失信行为记录名单" ||
                normalize(element.innerText || element.textContent) ===
                    "严重失信主体名单查询"
            )).map(describe).slice(0, 20);

            return {
                generated_at: new Date().toISOString(),
                url: location.href,
                title: document.title,
                ready_state: document.readyState,
                viewport: {
                    width: window.innerWidth,
                    height: window.innerHeight,
                    device_pixel_ratio: window.devicePixelRatio
                },
                user_agent: navigator.userAgent,
                confirmed_shared_selectors: {
                    root: document.querySelectorAll("#blackNameList").length,
                    input: document.querySelectorAll(
                        "#blackNameList .jingquesearch-box " +
                        ".searchBox input[type='text']"
                    ).length,
                    button: document.querySelectorAll(
                        "#blackNameList .jingquesearch-box .infoCheckBtn"
                    ).length,
                    result: document.querySelectorAll(
                        "#blackNameList .jingqueresult-box"
                    ).length
                },
                confirmed_government_procurement_selectors: {
                    root: document.querySelectorAll(
                        "#govPurchaseCheck"
                    ).length,
                    input: document.querySelectorAll(
                        "#govPurchaseCheck .jingquesearch-box " +
                        ".searchBox input[type='text']"
                    ).length,
                    button: document.querySelectorAll(
                        "#govPurchaseCheck .jingquesearch-box " +
                        ".infoCheckBtn"
                    ).length,
                    result: document.querySelectorAll(
                        "#govPurchaseCheck .jingqueresult-box"
                    ).length
                },
                visible_inputs: inputs.map(describe),
                target_inputs: targets,
                headings
            };
        }
        """
    )
    output_root = Path(__file__).resolve().parents[2] / "output"
    output_root.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    diagnostic_path = (
        output_root
        / f"信用中国_政府采购页面结构诊断_{timestamp}.json"
    )
    diagnostic_path.write_text(
        json.dumps(diagnostic, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return diagnostic_path


async def find_visible_exact_entry(page, text: str):
    """优先返回可见的同名链接，并兼容官网的响应式重复节点。"""
    last_counts = (0, 0)

    for _ in range(120):
        link_matches = page.get_by_role("link", name=text, exact=True)
        text_matches = page.get_by_text(text, exact=True)
        link_count = await link_matches.count()
        text_count = await text_matches.count()
        last_counts = (link_count, text_count)

        # 页面可能同时保留桌面版和移动版导航节点。优先链接语义，
        # 同类中点击第一个可见项，跳转后的官方 URL 仍会严格校验。
        for matches, count in (
            (link_matches, link_count),
            (text_matches, text_count),
        ):
            for index in range(count):
                candidate = matches.nth(index)
                if await candidate.is_visible():
                    return candidate

        await page.wait_for_timeout(250)

    raise CreditChinaPageStructureError(
        f"页面在 30 秒内没有出现可见的精确入口“{text}”"
        f"（链接节点 {last_counts[0]} 个，文字节点 {last_counts[1]} 个）。"
    )


def classify_credit_china_state(
    state: dict[str, Any],
    expected_keyword: str,
) -> QueryOutcome | None:
    """把一次 DOM 观察转换为标准结果；返回 None 表示仍在加载。"""
    if state.get("captcha_visible"):
        return QueryOutcome(
            status=CheckStatus.PENDING_MANUAL_REVIEW,
            issues=("CAPTCHA_REQUIRED",),
            detail=(
                "查询后出现验证码，Octo 未填写或尝试绕过，"
                "本次需要人工复核。"
            ),
        )

    if not state.get("structure_ok"):
        return QueryOutcome(
            status=CheckStatus.QUERY_FAILED,
            issues=("PAGE_STRUCTURE_CHANGED",),
            detail="信用中国页面必要元素缺失，模块已停止自动判定。",
        )

    error_text = str(state.get("error_text") or "").strip()
    if error_text:
        return QueryOutcome(
            status=CheckStatus.QUERY_FAILED,
            issues=("SITE_ERROR",),
            detail=f"信用中国页面提示：{error_text}",
        )

    current_keyword = str(state.get("current_keyword") or "").strip()
    if current_keyword != expected_keyword.strip():
        return None

    entity_names = tuple(
        str(name).strip()
        for name in state.get("entity_names", [])
        if str(name).strip()
    )
    matched_keyword = expected_keyword.strip() in entity_names
    no_hit = bool(state.get("no_hit"))

    if no_hit and entity_names:
        return QueryOutcome(
            status=CheckStatus.PENDING_MANUAL_REVIEW,
            issues=("CONFLICTING_RESULT_STATE",),
            detail="页面同时出现结果记录和无结果提示，无法可靠判定。",
        )

    if matched_keyword:
        count = state.get("result_count")
        if not isinstance(count, int) or count < 0:
            count = None
        return QueryOutcome(
            status=CheckStatus.HIT,
            result_count=count,
            detail="查询结果表格中出现与检索词完全一致的主体名称。",
        )

    if entity_names:
        return QueryOutcome(
            status=CheckStatus.PENDING_MANUAL_REVIEW,
            issues=("RESULT_KEYWORD_MISMATCH",),
            detail=(
                "结果表格已出现，但主体名称与本次完整检索词不一致，"
                "未自动认定为命中。"
            ),
        )

    if no_hit:
        return QueryOutcome(
            status=CheckStatus.NO_HIT,
            result_count=0,
            detail=f"页面明确显示“{NO_HIT_TEXT}”。",
        )

    return None


async def inspect_credit_china_component_state(
    page,
    *,
    root_selector: str,
    input_selector: str,
    button_selector: str,
    result_selector: str,
) -> dict[str, Any]:
    """按指定查询组件读取结果状态，避免把页眉搜索框当成事项。"""
    return await page.evaluate(
        """
        (selectors) => {
            const visible = (element) => Boolean(
                element && (
                    element.offsetWidth ||
                    element.offsetHeight ||
                    element.getClientRects().length
                )
            );
            const normalize = (value) => (value || "")
                .replace(/\\s+/g, " ")
                .trim();

            const root = document.querySelector(selectors.root);
            const input = document.querySelector(selectors.input);
            const button = document.querySelector(selectors.button);
            const resultBox = document.querySelector(selectors.result);
            const captchaInput = document.querySelector("#vcode");
            const captchaPopup = document.querySelector(".vcodepop");

            const cells = resultBox
                ? Array.from(resultBox.querySelectorAll("th, td"))
                    .filter(visible)
                    .map((cell) => normalize(cell.textContent))
                    .filter(Boolean)
                : [];

            const entityNames = [];
            const recordCounts = [];
            for (let index = 0; index < cells.length; index += 1) {
                if (cells[index] === "主体名称" && cells[index + 1]) {
                    entityNames.push(cells[index + 1]);
                }
                if (cells[index] === "记录次数" && cells[index + 1]) {
                    const parsed = Number.parseInt(cells[index + 1], 10);
                    if (Number.isInteger(parsed) && parsed >= 0) {
                        recordCounts.push(parsed);
                    }
                }
            }

            const noHit = resultBox
                ? Array.from(resultBox.querySelectorAll("*"))
                    .some((element) => (
                        visible(element) &&
                        normalize(element.textContent) ===
                            "很抱歉，没有找到您搜索的数据"
                    ))
                : false;

            const resultText = resultBox
                ? normalize(resultBox.textContent)
                : "";
            const errorMarkers = [
                "系统繁忙",
                "服务异常",
                "请求失败",
                "加载失败",
                "网络异常"
            ];
            const errorText = errorMarkers.find(
                (marker) => resultText.includes(marker)
            ) || "";

            return {
                structure_ok: Boolean(
                    root && input && button && resultBox &&
                    visible(input) && visible(button)
                ),
                current_keyword: input ? normalize(input.value) : "",
                captcha_visible: Boolean(
                    visible(captchaInput) || visible(captchaPopup)
                ),
                no_hit: noHit,
                entity_names: entityNames,
                result_count: recordCounts.length
                    ? recordCounts.reduce((total, value) => total + value, 0)
                    : (entityNames.length || null),
                error_text: errorText
            };
        }
        """,
        {
            "root": root_selector,
            "input": input_selector,
            "button": button_selector,
            "result": result_selector,
        },
    )


async def inspect_credit_china_state(page) -> dict[str, Any]:
    """读取严重失信主体名单查询组件的必要状态。"""
    return await inspect_credit_china_component_state(
        page,
        root_selector=PAGE_ROOT_SELECTOR,
        input_selector=SEARCH_INPUT_SELECTOR,
        button_selector=SEARCH_BUTTON_SELECTOR,
        result_selector=RESULT_BOX_SELECTOR,
    )


async def validate_credit_china_page(page) -> None:
    """确认当前页面就是已经核实的严重失信主体名单查询页。"""
    parsed_url = urlparse(page.url)
    expected_path = urlparse(CREDIT_CHINA_URL).path.rstrip("/")
    current_path = parsed_url.path.rstrip("/")

    if (
        parsed_url.hostname not in {
            "www.creditchina.gov.cn",
            "creditchina.gov.cn",
        }
        or current_path != expected_path
    ):
        raise CreditChinaPageStructureError(
            "当前页面不是已确认的信用中国严重失信主体名单查询页："
            f"{page.url}"
        )

    selectors = {
        "页面根节点": (PAGE_ROOT_SELECTOR, True),
        "企业名称输入框": (SEARCH_INPUT_SELECTOR, True),
        "查询按钮": (SEARCH_BUTTON_SELECTOR, True),
        # 官网在首次查询前会把结果区设为 display:none；这里确认节点
        # 存在即可，提交后再由终态检测确认它是否显示有效结果。
        "查询结果区域": (RESULT_BOX_SELECTOR, False),
    }
    errors: list[str] = []

    for label, (selector, must_be_visible) in selectors.items():
        locator = page.locator(selector)
        count = await locator.count()
        if count != 1:
            errors.append(f"{label}数量为 {count}")
            continue
        if must_be_visible and not await locator.is_visible():
            errors.append(f"{label}不可见")

    if errors:
        raise CreditChinaPageStructureError(
            "信用中国页面结构与已确认页面不一致：" + "；".join(errors)
        )


async def validate_government_procurement_page(page) -> None:
    """验证已确认的信用中国政府采购专项查询页面。"""
    parsed_url = urlparse(page.url)
    expected_path = urlparse(GOVERNMENT_PROCUREMENT_URL).path.rstrip("/")
    if (
        parsed_url.hostname not in {
            "www.creditchina.gov.cn",
            "creditchina.gov.cn",
        }
        or parsed_url.path.rstrip("/") != expected_path
    ):
        raise CreditChinaPageStructureError(
            "当前页面不是已确认的政府采购严重违法失信行为记录名单页面："
            f"{page.url}"
        )

    # 两个事项的内部类名相同，但根节点不同。政府采购必须限定在
    # #govPurchaseCheck 内，才能排除页眉的全站搜索框。
    await find_visible_exact_entry(page, GOVERNMENT_PROCUREMENT_LABEL)
    selectors = {
        "页面根节点": (GOVERNMENT_PROCUREMENT_ROOT_SELECTOR, True),
        "企业名称输入框": (
            GOVERNMENT_PROCUREMENT_SEARCH_INPUT_SELECTOR,
            True,
        ),
        "查询按钮": (
            GOVERNMENT_PROCUREMENT_SEARCH_BUTTON_SELECTOR,
            True,
        ),
        "查询结果区域": (
            GOVERNMENT_PROCUREMENT_RESULT_BOX_SELECTOR,
            False,
        ),
    }
    errors: list[str] = []
    for label, (selector, must_be_visible) in selectors.items():
        locator = page.locator(selector)
        count = await locator.count()
        if count != 1:
            errors.append(f"{label}数量为 {count}")
            continue
        if must_be_visible and not await locator.is_visible():
            errors.append(f"{label}不可见")

    if errors:
        raise CreditChinaPageStructureError(
            "政府采购页面查询组件结构异常：" + "；".join(errors)
        )


async def inspect_government_procurement_state(
    page,
    expected_keyword: str,
) -> dict[str, Any]:
    """读取政府采购事项自己的查询组件状态。"""
    _ = expected_keyword
    return await inspect_credit_china_component_state(
        page,
        root_selector=GOVERNMENT_PROCUREMENT_ROOT_SELECTOR,
        input_selector=GOVERNMENT_PROCUREMENT_SEARCH_INPUT_SELECTOR,
        button_selector=GOVERNMENT_PROCUREMENT_SEARCH_BUTTON_SELECTOR,
        result_selector=GOVERNMENT_PROCUREMENT_RESULT_BOX_SELECTOR,
    )


async def navigate_credit_china_from_home(
    page,
    entry_label: str,
    target_url: str,
) -> int | None:
    """从官网首页经“信息公示”点击进入指定查询事项。"""
    current_url = urlparse(page.url)
    current_is_home = (
        current_url.hostname in {
            "www.creditchina.gov.cn",
            "creditchina.gov.cn",
        }
        and current_url.path.rstrip("/")
        == urlparse(CREDIT_CHINA_HOME_URL).path.rstrip("/")
    )

    if current_is_home:
        # 系统 Edge 在 Octo 接管前已正常打开首页；保留这一初始页面，
        # 避免接管后立刻重复发送首页导航请求。
        response_status = None
    else:
        response = await page.goto(
            CREDIT_CHINA_HOME_URL,
            wait_until="domcontentloaded",
            timeout=60_000,
        )
        response_status = response.status if response is not None else None

    try:
        publicity_entry = await find_visible_exact_entry(
            page,
            "信息公示",
        )
    except Exception as exc:
        status_detail = (
            f"（信用中国首页 HTTP {response_status}）"
            if response_status is not None and response_status >= 400
            else ""
        )
        raise CreditChinaNavigationError(
            "信用中国首页未找到可见的“信息公示”入口"
            f"{status_detail}。"
        ) from exc

    try:
        await publicity_entry.click()
        await page.wait_for_url(
            lambda url: (
                urlparse(url).hostname in {
                    "www.creditchina.gov.cn",
                    "creditchina.gov.cn",
                }
                and urlparse(url).path.rstrip("/")
                == urlparse(CREDIT_CHINA_PUBLICITY_URL).path.rstrip("/")
            ),
            wait_until="domcontentloaded",
            timeout=60_000,
        )
    except Exception as exc:
        raise CreditChinaNavigationError(
            "点击首页“信息公示”后未能进入已确认的信息公示页面。"
        ) from exc

    try:
        target_entry = await find_visible_exact_entry(
            page,
            entry_label,
        )
    except Exception as exc:
        raise CreditChinaNavigationError(
            f"信用中国信息公示页未找到可见的“{entry_label}”入口。"
        ) from exc

    try:
        await target_entry.click()
        await page.wait_for_url(
            lambda url: (
                urlparse(url).hostname in {
                    "www.creditchina.gov.cn",
                    "creditchina.gov.cn",
                }
                and urlparse(url).path.rstrip("/")
                == urlparse(target_url).path.rstrip("/")
            ),
            wait_until="domcontentloaded",
            timeout=60_000,
        )
    except Exception as exc:
        raise CreditChinaNavigationError(
            f"点击“{entry_label}”后未能进入已确认的目标页面。"
        ) from exc

    return response_status


async def prepare_credit_china_page(page) -> int | None:
    """从官网首页逐级点击进入严重失信主体名单查询页。"""
    response_status = await navigate_credit_china_from_home(
        page,
        SERIOUS_DISHONEST_LABEL,
        CREDIT_CHINA_URL,
    )

    try:
        await page.locator(PAGE_ROOT_SELECTOR).wait_for(
            state="visible",
            timeout=30_000,
        )
    except Exception as exc:
        status_detail = (
            f"（信用中国首页 HTTP {response_status}）"
            if response_status is not None and response_status >= 400
            else ""
        )
        raise CreditChinaNavigationError(
            f"信用中国目标查询页未在 30 秒内完成加载{status_detail}。"
        ) from exc

    try:
        await validate_credit_china_page(page)
    except CreditChinaPageStructureError as exc:
        if response_status is not None and response_status >= 400:
            raise CreditChinaNavigationError(
                "信用中国首页返回 "
                f"HTTP {response_status}，且目标页结构校验失败："
                f"{exc}"
            ) from exc
        raise

    return response_status


async def prepare_government_procurement_page(page) -> int | None:
    """从官网首页逐级点击进入政府采购专项查询页。"""
    response_status = await navigate_credit_china_from_home(
        page,
        GOVERNMENT_PROCUREMENT_LABEL,
        GOVERNMENT_PROCUREMENT_URL,
    )

    try:
        await page.locator(
            GOVERNMENT_PROCUREMENT_ROOT_SELECTOR
        ).wait_for(
            state="visible",
            timeout=30_000,
        )
    except Exception as exc:
        status_detail = (
            f"（信用中国首页 HTTP {response_status}）"
            if response_status is not None and response_status >= 400
            else ""
        )
        raise CreditChinaNavigationError(
            "信用中国政府采购查询组件未在 30 秒内完成加载"
            f"{status_detail}。"
        ) from exc

    try:
        await validate_government_procurement_page(page)
    except CreditChinaPageStructureError as exc:
        if response_status is not None and response_status >= 400:
            raise CreditChinaNavigationError(
                "信用中国首页返回 "
                f"HTTP {response_status}，且政府采购页面结构校验失败："
                f"{exc}"
            ) from exc
        raise
    return response_status


async def wait_for_credit_china_result(
    page,
    keyword: str,
    timeout_ms: int = RESULT_TIMEOUT_MS,
    captcha_is_terminal: bool = True,
    state_inspector=None,
) -> QueryOutcome:
    """等待同一终态连续稳定，验证码和异常状态优先返回。"""
    elapsed_ms = 0
    last_signature: tuple[Any, ...] | None = None
    stable_polls = 0

    while elapsed_ms <= timeout_ms:
        if state_inspector is None:
            state = await inspect_credit_china_state(page)
        else:
            state = await state_inspector(page, keyword)
        outcome = classify_credit_china_state(state, keyword)

        if (
            outcome is not None
            and outcome.status is CheckStatus.PENDING_MANUAL_REVIEW
            and "CAPTCHA_REQUIRED" in outcome.issues
            and not captcha_is_terminal
        ):
            # 人工已经点击“继续”后，给网页时间完成验证码校验和结果加载；
            # 仍不识别、填写或提交验证码。
            outcome = None

        if outcome is not None:
            if outcome.status in {
                CheckStatus.QUERY_FAILED,
                CheckStatus.PENDING_MANUAL_REVIEW,
            }:
                return outcome

            signature = (
                outcome.status.value,
                outcome.result_count,
                tuple(state.get("entity_names", [])),
                bool(state.get("no_hit")),
                state.get("current_keyword"),
            )
            if signature == last_signature:
                stable_polls += 1
            else:
                last_signature = signature
                stable_polls = 1

            if stable_polls >= RESULT_STABLE_POLLS:
                return outcome
        else:
            last_signature = None
            stable_polls = 0

        await page.wait_for_timeout(RESULT_POLL_MS)
        elapsed_ms += RESULT_POLL_MS

    return QueryOutcome(
        status=CheckStatus.PENDING_MANUAL_REVIEW,
        issues=(
            (
                "CAPTCHA_NOT_CLEARED"
                if not captcha_is_terminal
                else "RESULT_STATE_TIMEOUT"
            ),
        ),
        detail=(
            "等待人工完成验证码期间，弹窗仍未消失或结果仍无法可靠判定。"
            if not captcha_is_terminal
            else "查询页在规定时间内未出现可可靠判定的命中、无结果或"
            "技术失败状态。"
        ),
    )


async def handle_credit_china_manual_captcha(
    page,
    company_name: str,
    index: int,
    total: int,
    manual_captcha_handler: ManualCaptchaHandler | None,
    state_inspector=None,
    manual_wait_timeout_ms: int = MANUAL_CAPTCHA_TIMEOUT_MS,
) -> QueryOutcome:
    """等待人工完成验证码，并以页面状态为准自动续跑。

    Octo 始终不识别、填写或提交验证码。页面监测任务与可选的 Gradio
    备用控制并行：正常情况下，用户只需在 Chrome 中完成验证；结果稳定后
    页面监测任务会直接返回，无需再回到 Gradio 点击确认。
    """
    result_task = asyncio.create_task(
        wait_for_credit_china_result(
            page,
            company_name,
            timeout_ms=manual_wait_timeout_ms,
            captcha_is_terminal=False,
            state_inspector=state_inspector,
        )
    )
    control_task = (
        asyncio.create_task(
            manual_captcha_handler(company_name, index, total)
        )
        if manual_captcha_handler is not None
        else None
    )
    tasks = [result_task]
    if control_task is not None:
        tasks.append(control_task)

    try:
        if control_task is None:
            return await result_task

        while True:
            done, _ = await asyncio.wait(
                {result_task, control_task},
                return_when=asyncio.FIRST_COMPLETED,
            )

            # 页面结果优先：即使备用按钮恰好同时超时或被点击，也以已经
            # 稳定归属于当前企业的结果为准。
            if result_task in done:
                try:
                    return result_task.result()
                except Exception:
                    # 页面监测异常与“跳过”恰好同时发生时，尊重用户明确
                    # 选择，不把验证码现场升级成技术失败。
                    if control_task in done and not control_task.result():
                        return QueryOutcome(
                            status=CheckStatus.PENDING_MANUAL_REVIEW,
                            issues=("CAPTCHA_MANUAL_NOT_COMPLETED",),
                            detail=(
                                "人工选择跳过当前验证码；Octo 未填写、识别或"
                                "绕过验证码，本次保留为待人工复核。"
                            ),
                        )
                    raise

            confirmed = control_task.result()
            if not confirmed:
                return QueryOutcome(
                    status=CheckStatus.PENDING_MANUAL_REVIEW,
                    issues=("CAPTCHA_MANUAL_NOT_COMPLETED",),
                    detail=(
                        "人工选择跳过当前验证码；Octo 未填写、识别或绕过"
                        "验证码，本次保留为待人工复核。"
                    ),
                )

            # “继续”只是异常备用信号。页面监测从验证码出现起一直运行，
            # 此处仍等待它确认弹层消失且当前企业结果稳定。
            return await result_task
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def prepare_credit_china_capture_view(
    page,
    root_selector: str = PAGE_ROOT_SELECTOR,
) -> None:
    """把查询事项、关键词和结果区放入同一屏，并保留系统时间。"""
    await restore_browser_window(
        page=page,
        width=1440,
        height=1000,
        left=30,
        top=25,
    )
    await page.bring_to_front()
    await page.evaluate(
        """
        (rootSelector) => {
            const root = document.querySelector(rootSelector);
            if (!root) return;
            const top = root.getBoundingClientRect().top + window.scrollY;
            window.scrollTo(0, Math.max(0, top - 20));
        }
        """,
        root_selector,
    )
    await page.wait_for_timeout(800)


async def capture_credit_china_full_screen(
    page,
    screenshot_path: Path,
    root_selector: str = PAGE_ROOT_SELECTOR,
) -> None:
    """整屏截图失败时重试一次；仍失败则由调用者转为查询失败。"""
    errors: list[str] = []

    for _ in range(2):
        try:
            await prepare_credit_china_capture_view(page, root_selector)
            capture_full_screen_with_system_clock(screenshot_path)
            if screenshot_path.exists() and screenshot_path.stat().st_size > 0:
                return
            raise RuntimeError("截图文件未生成或为空。")
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
            await page.wait_for_timeout(700)

    raise RuntimeError(
        "信用中国整屏证据截图连续失败：" + "；".join(errors)
    )


async def safe_page_metadata(page) -> tuple[str, str]:
    try:
        title = await page.title()
    except Exception:
        title = ""
    try:
        url = page.url
    except Exception:
        url = ""
    return title, url


async def capture_diagnostic_evidence(
    page,
    full_screen_path: Path,
    page_fallback_path: Path,
    root_selector: str = PAGE_ROOT_SELECTOR,
) -> tuple[list[str], str]:
    """待复核/失败时保留现场；网页截图文件名会明确标注兜底。"""
    try:
        await capture_credit_china_full_screen(
            page,
            full_screen_path,
            root_selector,
        )
        return [full_screen_path.name], ""
    except Exception as screen_error:
        try:
            await capture_page_screenshot(
                page=page,
                path=page_fallback_path,
                full_page=True,
            )
            return [page_fallback_path.name], str(screen_error)
        except Exception as page_error:
            return [], f"{screen_error}；网页截图也失败：{page_error}"


async def search_serious_dishonest_entity(
    page,
    company_name: str,
    index: int,
    total: int,
    output_dir: Path,
    manual_captcha_handler: ManualCaptchaHandler | None = None,
    filename_detail: str = "",
) -> tuple[SearchRecord, str]:
    """检索一家企业的严重失信主体名单并保存证据。"""
    success_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CREDIT_CHINA_OUTPUT_NAME,
        detail=filename_detail,
    )
    review_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CREDIT_CHINA_OUTPUT_NAME,
        detail="_".join(filter(None, (filename_detail, "待人工复核"))),
    )
    review_fallback_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CREDIT_CHINA_OUTPUT_NAME,
        detail="_".join(
            filter(None, (filename_detail, "待人工复核_网页"))
        ),
    )
    failure_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CREDIT_CHINA_OUTPUT_NAME,
        detail="_".join(filter(None, (filename_detail, "查询失败现场"))),
    )
    failure_fallback_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CREDIT_CHINA_OUTPUT_NAME,
        detail="_".join(
            filter(None, (filename_detail, "查询失败现场_网页"))
        ),
    )

    record = SearchRecord(
        index=index,
        site_name=CREDIT_CHINA_SITE_NAME,
        keyword=company_name,
        check_type=SERIOUS_DISHONEST_ENTITIES,
        extra_fields={
            "检索事项": SERIOUS_DISHONEST_LABEL,
            "结果判定": "",
            "人工接管状态": "未触发",
            "备注": "",
        },
    )
    manual_captcha_used = False

    try:
        await page.bring_to_front()
        await prepare_credit_china_page(page)

        search_input = page.locator(SEARCH_INPUT_SELECTOR)
        search_button = page.locator(SEARCH_BUTTON_SELECTOR)
        await search_input.fill(company_name)
        await search_button.click()

        outcome = await wait_for_credit_china_result(page, company_name)
        if (
            outcome.status is CheckStatus.PENDING_MANUAL_REVIEW
            and "CAPTCHA_REQUIRED" in outcome.issues
        ):
            manual_captcha_used = True
            outcome = await handle_credit_china_manual_captcha(
                page=page,
                company_name=company_name,
                index=index,
                total=total,
                manual_captcha_handler=manual_captcha_handler,
            )
        page_title, source_url = await safe_page_metadata(page)
        record.page_title = page_title

        if outcome.status in {CheckStatus.HIT, CheckStatus.NO_HIT}:
            # 给图片、表格和潜在风控弹窗留出额外加载时间，再进行最终
            # 观察；防止“结果刚出现就截图”或晚到验证码造成错误留痕。
            await page.wait_for_timeout(2_000)
            final_state = await inspect_credit_china_state(page)
            final_outcome = classify_credit_china_state(
                final_state,
                company_name,
            )
            if (
                final_outcome is None
                or final_outcome.status != outcome.status
            ):
                outcome = QueryOutcome(
                    status=CheckStatus.PENDING_MANUAL_REVIEW,
                    issues=("RESULT_CHANGED_BEFORE_CAPTURE",),
                    detail="截图前页面状态发生变化，未保存为成功结果。",
                )
            else:
                await capture_credit_china_full_screen(page, success_path)
                record.screenshot_file = success_path.name
                record.set_check_result(
                    outcome.status,
                    check_type=SERIOUS_DISHONEST_ENTITIES,
                    query_keyword=company_name,
                    result_count=outcome.result_count,
                    source_url=source_url,
                    evidence_files=[success_path.name],
                    issues=(
                        list(outcome.issues)
                        + (
                            ["CAPTCHA_MANUALLY_COMPLETED"]
                            if manual_captcha_used
                            else []
                        )
                    ),
                )
                record.set_extra(
                    结果判定=outcome.status.value,
                    人工接管状态=(
                        "人工完成后自动续跑"
                        if manual_captcha_used
                        else "未触发"
                    ),
                    备注=outcome.detail,
                )
                return (
                    record,
                    f"【{index}/{total}】{company_name}："
                    f"{outcome.status.value}",
                )

        if outcome.status is CheckStatus.PENDING_MANUAL_REVIEW:
            evidence_files, capture_issue = await capture_diagnostic_evidence(
                page,
                review_path,
                review_fallback_path,
            )
            record.screenshot_file = evidence_files[0] if evidence_files else ""
            issues = list(outcome.issues)
            detail = outcome.detail
            if capture_issue:
                issues.append("EVIDENCE_FULL_SCREEN_CAPTURE_FAILED")
                detail += f" 整屏截图失败，已尝试网页兜底：{capture_issue}"
            record.set_check_result(
                outcome.status,
                check_type=SERIOUS_DISHONEST_ENTITIES,
                query_keyword=company_name,
                result_count=outcome.result_count,
                source_url=source_url,
                evidence_files=evidence_files,
                needs_review=True,
                issues=issues,
            )
            record.set_extra(
                结果判定=outcome.status.value,
                人工接管状态=(
                    "待人工复核"
                    if manual_captcha_used
                    else "未触发"
                ),
                备注=detail,
            )
            return (
                record,
                f"【{index}/{total}】{company_name}："
                f"PENDING_MANUAL_REVIEW - {outcome.detail}",
            )

        if "PAGE_STRUCTURE_CHANGED" in outcome.issues:
            raise CreditChinaPageStructureError(
                outcome.detail or "信用中国页面结构发生变化。"
            )
        raise CreditChinaNavigationError(
            outcome.detail or "信用中国查询失败。"
        )

    except Exception as exc:
        page_title, source_url = await safe_page_metadata(page)
        record.page_title = page_title
        issue_code = (
            "PAGE_STRUCTURE_CHANGED"
            if isinstance(exc, CreditChinaPageStructureError)
            else "QUERY_EXECUTION_FAILED"
        )
        evidence_files, capture_issue = await capture_diagnostic_evidence(
            page,
            failure_path,
            failure_fallback_path,
        )
        issues = [issue_code]
        if capture_issue:
            issues.append("EVIDENCE_FULL_SCREEN_CAPTURE_FAILED")
        record.screenshot_file = evidence_files[0] if evidence_files else ""
        detail = f"{type(exc).__name__}: {exc}"
        if capture_issue:
            detail += f"；现场截图说明：{capture_issue}"
        record.set_check_result(
            CheckStatus.QUERY_FAILED,
            check_type=SERIOUS_DISHONEST_ENTITIES,
            query_keyword=company_name,
            source_url=source_url,
            evidence_files=evidence_files,
            issues=issues,
            error_message=str(exc),
        )
        record.set_extra(
            结果判定=CheckStatus.QUERY_FAILED.value,
            备注=detail,
        )
        return (
            record,
            f"【{index}/{total}】{company_name}：QUERY_FAILED - {exc}",
        )


async def prepare_government_procurement_capture_view(page) -> None:
    """使政府采购事项、检索词和结果尽量处于同一整屏证据中。"""
    await prepare_credit_china_capture_view(
        page,
        GOVERNMENT_PROCUREMENT_ROOT_SELECTOR,
    )


async def search_government_procurement_blacklist(
    page,
    company_name: str,
    index: int,
    total: int,
    output_dir: Path,
    manual_captcha_handler: ManualCaptchaHandler | None = None,
    filename_detail: str = "",
) -> tuple[SearchRecord, str]:
    """检索信用中国政府采购严重违法失信行为记录名单。"""
    success_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CREDIT_CHINA_OUTPUT_NAME,
        detail=filename_detail,
    )
    review_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CREDIT_CHINA_OUTPUT_NAME,
        detail="_".join(filter(None, (filename_detail, "待人工复核"))),
    )
    review_fallback_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CREDIT_CHINA_OUTPUT_NAME,
        detail="_".join(
            filter(None, (filename_detail, "待人工复核_网页"))
        ),
    )
    failure_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CREDIT_CHINA_OUTPUT_NAME,
        detail="_".join(filter(None, (filename_detail, "查询失败现场"))),
    )
    failure_fallback_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        CREDIT_CHINA_OUTPUT_NAME,
        detail="_".join(
            filter(None, (filename_detail, "查询失败现场_网页"))
        ),
    )
    record = SearchRecord(
        index=index,
        site_name=CREDIT_CHINA_SITE_NAME,
        keyword=company_name,
        check_type=GOVERNMENT_PROCUREMENT_BLACKLIST,
        extra_fields={
            "检索事项": GOVERNMENT_PROCUREMENT_LABEL,
            "结果判定": "",
            "人工接管状态": "未触发",
            "备注": "",
        },
    )
    manual_captcha_used = False

    try:
        await page.bring_to_front()
        await prepare_government_procurement_page(page)
        search_input = page.locator(
            GOVERNMENT_PROCUREMENT_SEARCH_INPUT_SELECTOR
        )
        search_button = page.locator(
            GOVERNMENT_PROCUREMENT_SEARCH_BUTTON_SELECTOR
        )
        await search_input.fill(company_name)
        await search_button.click()

        outcome = await wait_for_credit_china_result(
            page,
            company_name,
            state_inspector=inspect_government_procurement_state,
        )
        if (
            outcome.status is CheckStatus.PENDING_MANUAL_REVIEW
            and "CAPTCHA_REQUIRED" in outcome.issues
        ):
            manual_captcha_used = True
            outcome = await handle_credit_china_manual_captcha(
                page=page,
                company_name=company_name,
                index=index,
                total=total,
                manual_captcha_handler=manual_captcha_handler,
                state_inspector=inspect_government_procurement_state,
            )

        page_title, source_url = await safe_page_metadata(page)
        record.page_title = page_title

        if outcome.status in {CheckStatus.HIT, CheckStatus.NO_HIT}:
            await page.wait_for_timeout(2_000)
            final_state = await inspect_government_procurement_state(
                page,
                company_name,
            )
            final_outcome = classify_credit_china_state(
                final_state,
                company_name,
            )
            if (
                final_outcome is None
                or final_outcome.status != outcome.status
            ):
                outcome = QueryOutcome(
                    status=CheckStatus.PENDING_MANUAL_REVIEW,
                    issues=("RESULT_CHANGED_BEFORE_CAPTURE",),
                    detail="截图前页面状态发生变化，未保存为成功结果。",
                )
            else:
                await prepare_government_procurement_capture_view(page)
                await capture_credit_china_full_screen(
                    page,
                    success_path,
                    GOVERNMENT_PROCUREMENT_ROOT_SELECTOR,
                )
                record.screenshot_file = success_path.name
                issues = list(outcome.issues)
                if manual_captcha_used:
                    issues.append("CAPTCHA_MANUALLY_COMPLETED")
                record.set_check_result(
                    outcome.status,
                    check_type=GOVERNMENT_PROCUREMENT_BLACKLIST,
                    query_keyword=company_name,
                    result_count=outcome.result_count,
                    source_url=source_url,
                    evidence_files=[success_path.name],
                    issues=issues,
                )
                record.set_extra(
                    结果判定=outcome.status.value,
                    人工接管状态=(
                        "人工完成后自动续跑"
                        if manual_captcha_used
                        else "未触发"
                    ),
                    备注=outcome.detail,
                )
                return (
                    record,
                    f"【{index}/{total}】{company_name}｜政府采购："
                    f"{outcome.status.value}",
                )

        if outcome.status is CheckStatus.PENDING_MANUAL_REVIEW:
            await prepare_government_procurement_capture_view(page)
            evidence_files, capture_issue = await capture_diagnostic_evidence(
                page,
                review_path,
                review_fallback_path,
                GOVERNMENT_PROCUREMENT_ROOT_SELECTOR,
            )
            issues = list(outcome.issues)
            detail = outcome.detail
            if capture_issue:
                issues.append("EVIDENCE_FULL_SCREEN_CAPTURE_FAILED")
                detail += f" 整屏截图失败，已尝试网页兜底：{capture_issue}"
            record.screenshot_file = evidence_files[0] if evidence_files else ""
            record.set_check_result(
                outcome.status,
                check_type=GOVERNMENT_PROCUREMENT_BLACKLIST,
                query_keyword=company_name,
                result_count=outcome.result_count,
                source_url=source_url,
                evidence_files=evidence_files,
                needs_review=True,
                issues=issues,
            )
            record.set_extra(
                结果判定=outcome.status.value,
                人工接管状态=(
                    "待人工复核" if manual_captcha_used else "未触发"
                ),
                备注=detail,
            )
            return (
                record,
                f"【{index}/{total}】{company_name}｜政府采购："
                f"PENDING_MANUAL_REVIEW - {outcome.detail}",
            )

        if "PAGE_STRUCTURE_CHANGED" in outcome.issues:
            raise CreditChinaPageStructureError(outcome.detail)
        raise CreditChinaNavigationError(
            outcome.detail or "信用中国政府采购查询失败。"
        )

    except Exception as exc:
        page_title, source_url = await safe_page_metadata(page)
        record.page_title = page_title
        issue_code = (
            "PAGE_STRUCTURE_CHANGED"
            if isinstance(exc, CreditChinaPageStructureError)
            else "QUERY_EXECUTION_FAILED"
        )
        await prepare_government_procurement_capture_view(page)
        evidence_files, capture_issue = await capture_diagnostic_evidence(
            page,
            failure_path,
            failure_fallback_path,
            GOVERNMENT_PROCUREMENT_ROOT_SELECTOR,
        )
        issues = [issue_code]
        if capture_issue:
            issues.append("EVIDENCE_FULL_SCREEN_CAPTURE_FAILED")
        detail = f"{type(exc).__name__}: {exc}"
        if capture_issue:
            detail += f"；现场截图说明：{capture_issue}"
        record.screenshot_file = evidence_files[0] if evidence_files else ""
        record.set_check_result(
            CheckStatus.QUERY_FAILED,
            check_type=GOVERNMENT_PROCUREMENT_BLACKLIST,
            query_keyword=company_name,
            source_url=source_url,
            evidence_files=evidence_files,
            issues=issues,
            error_message=str(exc),
        )
        record.set_extra(
            结果判定=CheckStatus.QUERY_FAILED.value,
            人工接管状态=(
                "待人工复核" if manual_captcha_used else "未触发"
            ),
            备注=detail,
        )
        return (
            record,
            f"【{index}/{total}】{company_name}｜政府采购："
            f"QUERY_FAILED - {exc}",
        )


async def run_credit_china_search_batch_with_page(
    page,
    company_names_text: str,
    enabled_checks: tuple[str, ...] | list[str],
    manual_captcha_handler: ManualCaptchaHandler | None = None,
):
    """信用中国查询组批量入口，保持现有 ZIP/Excel/message 返回约定。"""
    company_names = parse_keywords(company_names_text)
    if not company_names:
        return None, None, "请输入至少一个公司名称。"

    checks = normalize_credit_china_checks(enabled_checks)
    if not checks:
        return None, None, "信用中国查询组未启用任何子项目。"

    if checks == (SERIOUS_DISHONEST_ENTITIES,):
        module_title = "信用中国（严重失信主体名单查询）"
        excel_filename = "严重失信主体名单检索记录.xlsx"
    elif checks == (GOVERNMENT_PROCUREMENT_BLACKLIST,):
        module_title = "信用中国（政府采购严重违法失信行为记录名单）"
        excel_filename = "政府采购严重违法失信检索记录.xlsx"
    else:
        module_title = "信用中国查询组"
        excel_filename = "信用中国查询组检索记录.xlsx"

    plan = build_query_plan(
        credit_china_enabled=True,
        credit_china_checks=checks,
    )
    task_keys = {task.task_key for task in plan}

    local_page_checks = {
        SERIOUS_DISHONEST_ENTITIES,
        GOVERNMENT_PROCUREMENT_BLACKLIST,
    }
    if any(check in checks for check in local_page_checks) and page is None:
        return None, None, "请先点击「打开信用中国」。"

    output_dir = create_batch_output_dir(CREDIT_CHINA_OUTPUT_NAME)
    records: list[SearchRecord] = []
    statuses: list[str] = []
    module_stopped = False
    local_check_count = sum(
        check in local_page_checks for check in checks
    )
    include_check_in_filename = local_check_count > 1

    for company_index, company_name in enumerate(company_names, start=1):
        for check in checks:
            if check == SERIOUS_DISHONEST_ENTITIES:
                record, status_text = await search_serious_dishonest_entity(
                    page=page,
                    company_name=company_name,
                    index=company_index,
                    total=len(company_names),
                    output_dir=output_dir,
                    manual_captcha_handler=manual_captcha_handler,
                    filename_detail=(
                        "严重失信主体名单"
                        if include_check_in_filename
                        else ""
                    ),
                )
                records.append(record)
                statuses.append(status_text)

                if "PAGE_STRUCTURE_CHANGED" in record.issues:
                    module_stopped = True
                    break

            elif check == GOVERNMENT_PROCUREMENT_BLACKLIST:
                record, status_text = (
                    await search_government_procurement_blacklist(
                        page=page,
                        company_name=company_name,
                        index=company_index,
                        total=len(company_names),
                        output_dir=output_dir,
                        manual_captcha_handler=manual_captcha_handler,
                        filename_detail=(
                            "政府采购严重违法失信"
                            if include_check_in_filename
                            else ""
                        ),
                    )
                )
                records.append(record)
                statuses.append(status_text)

                if "PAGE_STRUCTURE_CHANGED" in record.issues:
                    module_stopped = True
                    break

            elif check == DISHONEST_JUDGMENT_DEBTORS:
                # 此任务由 app.py 使用现有执行网 runner 统一执行，本 runner
                # 不创建第二套查询或伪造一条成功记录。
                continue

        if module_stopped:
            break

    delegated = EXECUTION_DISCLOSURE_TASK in task_keys
    delegation_message = (
        "\n失信被执行人已映射至现有 execution_disclosure 任务；"
        "信用中国 runner 未重复查询。"
        if delegated
        else ""
    )

    if not records:
        return (
            None,
            None,
            "信用中国没有需要由本模块执行的本地查询。"
            + delegation_message,
        )

    excel_path = write_records_to_excel(
        records=records,
        excel_path=output_dir / excel_filename,
    )
    zip_path = archive_output_dir(output_dir, include_root=True)

    counts = Counter(
        record.result_status.value
        for record in records
        if record.result_status is not None
    )
    stop_message = (
        "\n检测到页面结构变化，已停止信用中国模块，未继续处理剩余企业。"
        if module_stopped
        else ""
    )
    message = (
        f"{module_title}批量检索完成。\n"
        f"共生成：{len(records)} 条记录\n"
        f"HIT：{counts[CheckStatus.HIT.value]} 条\n"
        f"NO_HIT：{counts[CheckStatus.NO_HIT.value]} 条\n"
        f"QUERY_FAILED：{counts[CheckStatus.QUERY_FAILED.value]} 条\n"
        "PENDING_MANUAL_REVIEW："
        f"{counts[CheckStatus.PENDING_MANUAL_REVIEW.value]} 条\n"
        f"保存目录：{output_dir}\n"
        f"压缩包：{zip_path}\n"
        f"{delegation_message}{stop_message}\n\n"
        + "\n".join(statuses)
    )

    return zip_path, excel_path, message
