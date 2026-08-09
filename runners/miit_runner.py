from pathlib import Path
from urllib.parse import urlencode

from runners.common.browser_manager import restore_browser_window
from runners.common.output_manager import (
    archive_output_dir,
    create_batch_output_dir,
    write_records_to_excel,
)
from runners.common.result_model import SearchRecord
from runners.common.runner_utils import (
    company_screenshot_filename,
    parse_keywords,
)
from runners.common.screenshot_manager import (
    capture_full_screen_with_system_clock,
    capture_page_screenshot,
)


MIIT_SEARCH_BASE_URL = "https://www.miit.gov.cn/search/index.html"
MIIT_WEBSITE_ID = "110000000000000"
MIIT_SITE_NAME = "工业和信息化部统一检索平台"
MIIT_OUTPUT_NAME = "工信部"
MIIT_SEARCH_INPUT_SELECTOR = "#q"
MIIT_SEARCH_BUTTON_SELECTOR = "#ipt_btn"
MIIT_ADVANCED_TOGGLE_SELECTOR = ".ui-search-btn-adv"
MIIT_ADVANCED_BOX_SELECTOR = "#jsearch-adv-box"
MIIT_EXACT_KEYWORD_SELECTOR = "#pq"
MIIT_ANY_KEYWORD_SELECTOR = "#oq"
MIIT_EXCLUDE_KEYWORD_SELECTOR = "#eq"
MIIT_RESULT_ITEM_SELECTOR = ".jcse-result-box.news-result"
MIIT_NO_RESULT_SELECTOR = ".ui-noresult-box"
MIIT_AUTOCOMPLETE_SELECTOR = ".autocomplete-suggestions"
MIIT_HISTORY_LIST_SELECTOR = "#historylist"
MIIT_INITIAL_READY_TIMEOUT_MS = 60000
MIIT_RESULT_TIMEOUT_MS = 60000
MIIT_STABILITY_POLL_MS = 400
MIIT_STABILITY_REQUIRED_POLLS = 4
MIIT_SCREENSHOT_SETTLE_MS = 2000
MIIT_SUGGESTION_REOPEN_WAIT_MS = 1000
MIIT_SUGGESTION_CLOSED_POLL_MS = 300
MIIT_SUGGESTION_CLOSED_REQUIRED_POLLS = 5
MIIT_SUGGESTION_DISMISS_ATTEMPTS = 3
MIIT_SCREEN_CAPTURE_ATTEMPTS = 3
MIIT_SCREEN_CAPTURE_RETRY_MS = 1000


def build_miit_search_url(keyword: str = "") -> str:
    """
    构造工信部统一检索平台 URL。

    空关键词用于每家公司开始前取得干净页面。保留 keyword 参数，
    方便排障时生成同站点的普通关键词 URL；批量任务本身始终通过
    网页上的“高级检索”完成。
    """
    query = urlencode(
        {
            "websiteid": MIIT_WEBSITE_ID,
            "pg": "",
            "p": "",
            "tpl": "",
            "category": "",
            "jsflIndexSeleted": "",
            "q": keyword,
        }
    )
    return f"{MIIT_SEARCH_BASE_URL}?{query}"


# app.py 打开工信部浏览器时使用无历史结果的干净入口。
MIIT_URL = build_miit_search_url()


async def get_miit_result_state(page) -> dict:
    """
    获取当前工信部检索结果状态。
    """
    return await page.evaluate(
        """
        ({
            resultSelector,
            noResultSelector,
            advancedBoxSelector,
            exactKeywordSelector,
            autocompleteSelector,
            historyListSelector,
        }) => {
            const isVisible = (element) => {
                const rect = element.getBoundingClientRect();
                const style = window.getComputedStyle(element);

                return (
                    rect.width > 0 &&
                    rect.height > 0 &&
                    style.display !== "none" &&
                    style.visibility !== "hidden"
                );
            };

            const results = Array.from(
                document.querySelectorAll(resultSelector)
            );
            const noResultBoxes = Array.from(
                document.querySelectorAll(noResultSelector)
            );
            const visibleResults = results.filter(isVisible);
            const visibleNoResultBoxes = noResultBoxes.filter(isVisible);
            const queryInput = document.querySelector("#q");
            const exactKeywordInput = document.querySelector(
                exactKeywordSelector
            );
            const advancedBox = document.querySelector(
                advancedBoxSelector
            );
            const totalInput = document.querySelector("#total");
            const autocompletes = Array.from(
                document.querySelectorAll(autocompleteSelector)
            );
            const historyLists = Array.from(
                document.querySelectorAll(historyListSelector)
            );
            const keyword = queryInput ? queryInput.value.trim() : "";
            const resultTexts = visibleResults.map(
                (element) => (element.innerText || "").trim()
            );

            return {
                keyword,
                exact_keyword: exactKeywordInput
                    ? exactKeywordInput.value.trim()
                    : "",
                advanced_search_open: advancedBox
                    ? isVisible(advancedBox)
                    : false,
                result_count: results.length,
                visible_result_count: visibleResults.length,
                matching_visible_result_count: keyword
                    ? resultTexts.filter((text) => text.includes(keyword)).length
                    : 0,
                no_result_visible: visibleNoResultBoxes.length > 0,
                total: totalInput ? totalInput.value.trim() : "",
                result_signature: [
                    totalInput ? totalInput.value.trim() : "",
                    visibleNoResultBoxes.length > 0 ? "no-result" : "results",
                    ...resultTexts,
                ].join("\u241e"),
                autocomplete_visible: autocompletes.some(isVisible),
                history_visible: historyLists.some(isVisible),
            };
        }
        """,
        {
            "resultSelector": MIIT_RESULT_ITEM_SELECTOR,
            "noResultSelector": MIIT_NO_RESULT_SELECTOR,
            "advancedBoxSelector": MIIT_ADVANCED_BOX_SELECTOR,
            "exactKeywordSelector": MIIT_EXACT_KEYWORD_SELECTOR,
            "autocompleteSelector": MIIT_AUTOCOMPLETE_SELECTOR,
            "historyListSelector": MIIT_HISTORY_LIST_SELECTOR,
        },
    )


def is_miit_terminal_state(state: dict, keyword: str) -> bool:
    """
    判断页面结果是否确实属于当前高级检索关键词。

    工信部空白入口本身会异步加载热门结果，不能只凭“页面上已有
    结果卡片”判定当前检索完成。
    """
    normalized_keyword = keyword.strip()

    if state.get("keyword", "").strip() != normalized_keyword:
        return False

    if state.get("exact_keyword", "").strip() != normalized_keyword:
        return False

    has_matching_result = (
        state.get("matching_visible_result_count", 0) > 0
    )
    has_explicit_no_result = (
        bool(state.get("no_result_visible"))
        and state.get("visible_result_count", 0) == 0
    )

    return has_matching_result or has_explicit_no_result


def miit_state_signature(state: dict) -> tuple:
    """
    生成用于判断页面是否停止变化的轻量状态签名。
    """
    return (
        state.get("keyword", ""),
        state.get("exact_keyword", ""),
        state.get("visible_result_count", 0),
        state.get("matching_visible_result_count", 0),
        bool(state.get("no_result_visible")),
        state.get("total", ""),
        state.get("result_signature", ""),
    )


async def wait_for_miit_state_stability(
    page,
    *,
    keyword: str | None,
    timeout_ms: int,
) -> dict:
    """
    连续多次读取相同结果后才判定页面稳定。

    keyword=None 用于等待空白入口的默认结果完成；其他值用于等待
    当前企业的高级检索结果。
    """
    max_polls = max(
        MIIT_STABILITY_REQUIRED_POLLS,
        timeout_ms // MIIT_STABILITY_POLL_MS,
    )
    previous_signature = None
    stable_polls = 0
    last_state: dict = {}

    for _ in range(max_polls):
        last_state = await get_miit_result_state(page)

        if keyword is None:
            state_is_valid = (
                last_state.get("keyword", "").strip() == ""
                and (
                    last_state.get("visible_result_count", 0) > 0
                    or bool(last_state.get("no_result_visible"))
                )
            )
        else:
            state_is_valid = is_miit_terminal_state(
                last_state,
                keyword,
            )

        current_signature = (
            miit_state_signature(last_state)
            if state_is_valid
            else None
        )

        if current_signature is not None:
            if current_signature == previous_signature:
                stable_polls += 1
            else:
                stable_polls = 1
        else:
            stable_polls = 0

        if stable_polls >= MIIT_STABILITY_REQUIRED_POLLS:
            return last_state

        previous_signature = current_signature
        await page.wait_for_timeout(MIIT_STABILITY_POLL_MS)

    expected = "空白入口" if keyword is None else f"关键词「{keyword}」"
    raise RuntimeError(
        f"工信部{expected}的结果在 {timeout_ms / 1000:.0f} 秒内未稳定。"
    )


async def wait_for_miit_initial_page_ready(
    page,
    timeout_ms: int = MIIT_INITIAL_READY_TIMEOUT_MS,
) -> dict:
    """
    等待空白入口自己的异步默认检索完成，避免它覆盖首家公司结果。
    """
    await page.wait_for_function(
        """
        ({ resultSelector, noResultSelector }) => {
            const queryInput = document.querySelector("#q");

            if (!queryInput || queryInput.value.trim() !== "") {
                return false;
            }

            const isVisible = (element) => {
                const rect = element.getBoundingClientRect();
                const style = window.getComputedStyle(element);

                return (
                    rect.width > 0 &&
                    rect.height > 0 &&
                    style.display !== "none" &&
                    style.visibility !== "hidden"
                );
            };

            const hasVisibleResult = Array.from(
                document.querySelectorAll(resultSelector)
            ).some(isVisible);
            const hasVisibleNoResult = Array.from(
                document.querySelectorAll(noResultSelector)
            ).some(isVisible);

            return hasVisibleResult || hasVisibleNoResult;
        }
        """,
        arg={
            "resultSelector": MIIT_RESULT_ITEM_SELECTOR,
            "noResultSelector": MIIT_NO_RESULT_SELECTOR,
        },
        timeout=timeout_ms,
    )

    return await wait_for_miit_state_stability(
        page,
        keyword=None,
        timeout_ms=timeout_ms,
    )


async def wait_for_miit_result_state(
    page,
    keyword: str,
    timeout_ms: int = MIIT_RESULT_TIMEOUT_MS,
) -> dict:
    """
    等待工信部页面出现“结果列表”或“明确无结果”状态。

    不再依赖固定等待 6 秒，避免网速较慢时截到尚未加载的空白页。
    """
    await page.wait_for_function(
        """
        ({
            keyword,
            resultSelector,
            noResultSelector,
            exactKeywordSelector,
        }) => {
            const queryInput = document.querySelector("#q");
            const exactKeywordInput = document.querySelector(
                exactKeywordSelector
            );
            const isVisible = (element) => {
                const rect = element.getBoundingClientRect();
                const style = window.getComputedStyle(element);

                return (
                    rect.width > 0 &&
                    rect.height > 0 &&
                    style.display !== "none" &&
                    style.visibility !== "hidden"
                );
            };

            if (
                !queryInput ||
                queryInput.value.trim() !== keyword.trim() ||
                !exactKeywordInput ||
                exactKeywordInput.value.trim() !== keyword.trim()
            ) {
                return false;
            }

            const hasMatchingVisibleResult = Array.from(
                document.querySelectorAll(resultSelector)
            ).filter(isVisible).some(
                (element) => (
                    (element.innerText || "").includes(keyword.trim())
                )
            );

            const hasVisibleNoResult = Array.from(
                document.querySelectorAll(noResultSelector)
            ).some(isVisible);

            return hasMatchingVisibleResult || hasVisibleNoResult;
        }
        """,
        arg={
            "keyword": keyword,
            "resultSelector": MIIT_RESULT_ITEM_SELECTOR,
            "noResultSelector": MIIT_NO_RESULT_SELECTOR,
            "exactKeywordSelector": MIIT_EXACT_KEYWORD_SELECTOR,
        },
        timeout=timeout_ms,
    )

    return await wait_for_miit_state_stability(
        page,
        keyword=keyword,
        timeout_ms=timeout_ms,
    )


async def wait_for_miit_search_controls(page):
    """
    等待并校验唯一的顶部检索输入框和检索按钮。
    """
    await page.wait_for_function(
        """
        ({
            inputSelector,
            buttonSelector,
            advancedToggleSelector,
            exactKeywordSelector,
            anyKeywordSelector,
            excludeKeywordSelector,
        }) => (
            document.querySelectorAll(inputSelector).length === 1 &&
            document.querySelectorAll(buttonSelector).length === 1 &&
            document.querySelectorAll(advancedToggleSelector).length === 1 &&
            document.querySelectorAll(exactKeywordSelector).length === 1 &&
            document.querySelectorAll(anyKeywordSelector).length === 1 &&
            document.querySelectorAll(excludeKeywordSelector).length === 1
        )
        """,
        arg={
            "inputSelector": MIIT_SEARCH_INPUT_SELECTOR,
            "buttonSelector": MIIT_SEARCH_BUTTON_SELECTOR,
            "advancedToggleSelector": MIIT_ADVANCED_TOGGLE_SELECTOR,
            "exactKeywordSelector": MIIT_EXACT_KEYWORD_SELECTOR,
            "anyKeywordSelector": MIIT_ANY_KEYWORD_SELECTOR,
            "excludeKeywordSelector": MIIT_EXCLUDE_KEYWORD_SELECTOR,
        },
        timeout=20000,
    )

    search_input = page.locator(MIIT_SEARCH_INPUT_SELECTOR)
    search_button = page.locator(MIIT_SEARCH_BUTTON_SELECTOR)

    input_count = await search_input.count()
    button_count = await search_button.count()

    if input_count != 1:
        raise RuntimeError(
            f"工信部顶部检索框数量异常：找到 {input_count} 个。"
        )

    if button_count != 1:
        raise RuntimeError(
            f"工信部检索按钮数量异常：找到 {button_count} 个。"
        )

    await search_input.wait_for(state="visible", timeout=20000)
    await search_button.wait_for(state="visible", timeout=20000)

    if not await search_button.is_enabled():
        raise RuntimeError("工信部检索按钮当前不可用。")

    return search_input, search_button


async def fill_miit_advanced_search(page, keyword: str):
    """
    正常点击网页“高级检索”，并仅填写“包含以下完整关键词”。

    顶部检索框与完整关键词框都保留公司名，以匹配官网展开后的
    可见状态；任意关键词和排除关键词始终清空。
    """
    search_input, search_button = await wait_for_miit_search_controls(page)

    advanced_toggle = page.locator(MIIT_ADVANCED_TOGGLE_SELECTOR)
    advanced_box = page.locator(MIIT_ADVANCED_BOX_SELECTOR)
    exact_keyword_input = page.locator(MIIT_EXACT_KEYWORD_SELECTOR)
    any_keyword_input = page.locator(MIIT_ANY_KEYWORD_SELECTOR)
    exclude_keyword_input = page.locator(MIIT_EXCLUDE_KEYWORD_SELECTOR)

    locator_counts = {
        "高级检索按钮": await advanced_toggle.count(),
        "高级检索区域": await advanced_box.count(),
        "完整关键词输入框": await exact_keyword_input.count(),
        "任意关键词输入框": await any_keyword_input.count(),
        "排除关键词输入框": await exclude_keyword_input.count(),
    }

    abnormal_counts = {
        name: count
        for name, count in locator_counts.items()
        if count != 1
    }

    if abnormal_counts:
        details = "，".join(
            f"{name}={count}"
            for name, count in abnormal_counts.items()
        )
        raise RuntimeError(f"工信部高级检索控件数量异常：{details}。")

    await search_input.fill(keyword)

    # 官网顶部输入框有异步联想词。先用真实按键收起一次，避免它遮住
    # 随后展开的高级检索区域。
    await search_input.press("Escape")

    if not await advanced_box.is_visible():
        await advanced_toggle.click(timeout=10000)

    await advanced_box.wait_for(state="visible", timeout=10000)
    await exact_keyword_input.wait_for(state="visible", timeout=10000)

    await exact_keyword_input.fill(keyword)
    await any_keyword_input.fill("")
    await exclude_keyword_input.fill("")

    values = {
        "顶部检索框": await search_input.input_value(),
        "完整关键词": await exact_keyword_input.input_value(),
        "任意关键词": await any_keyword_input.input_value(),
        "排除关键词": await exclude_keyword_input.input_value(),
    }

    if values["顶部检索框"].strip() != keyword.strip():
        raise RuntimeError("工信部检索词未正确写入顶部检索框。")

    if values["完整关键词"].strip() != keyword.strip():
        raise RuntimeError("工信部检索词未正确写入完整关键词框。")

    if values["任意关键词"].strip() or values["排除关键词"].strip():
        raise RuntimeError("工信部高级检索的另外两栏未保持空白。")

    return search_input, search_button


async def run_miit_advanced_search_once(page, keyword: str) -> dict:
    """
    从干净入口完成一次真实的高级检索。
    """
    await page.goto(
        MIIT_URL,
        wait_until="domcontentloaded",
        timeout=60000,
    )

    # 空白入口会自动发起一次“默认热门结果”请求。首家公司时静态资源
    # 尚未缓存，这个请求可能晚于企业检索返回并覆盖页面，因此必须
    # 先等它完整结束，再开始填写公司名称。
    await wait_for_miit_initial_page_ready(
        page,
        timeout_ms=MIIT_INITIAL_READY_TIMEOUT_MS,
    )

    _, search_button = await fill_miit_advanced_search(page, keyword)
    await search_button.click(timeout=10000)

    return await wait_for_miit_result_state(
        page=page,
        keyword=keyword,
        timeout_ms=MIIT_RESULT_TIMEOUT_MS,
    )


async def ensure_miit_advanced_search_visible(page, keyword: str) -> None:
    """
    确保截图时高级检索区域展开，且三栏仍对应实际检索条件。
    """
    advanced_toggle = page.locator(MIIT_ADVANCED_TOGGLE_SELECTOR)
    advanced_box = page.locator(MIIT_ADVANCED_BOX_SELECTOR)
    exact_keyword_input = page.locator(MIIT_EXACT_KEYWORD_SELECTOR)
    any_keyword_input = page.locator(MIIT_ANY_KEYWORD_SELECTOR)
    exclude_keyword_input = page.locator(MIIT_EXCLUDE_KEYWORD_SELECTOR)

    if not await advanced_box.is_visible():
        await advanced_toggle.click(timeout=10000)

    await advanced_box.wait_for(state="visible", timeout=10000)
    await exact_keyword_input.wait_for(state="visible", timeout=10000)

    values = {
        "完整关键词": await exact_keyword_input.input_value(),
        "任意关键词": await any_keyword_input.input_value(),
        "排除关键词": await exclude_keyword_input.input_value(),
    }

    if values["完整关键词"].strip() != keyword.strip():
        raise RuntimeError("工信部完整关键词在结果返回后发生变化。")

    if values["任意关键词"].strip() or values["排除关键词"].strip():
        raise RuntimeError("工信部高级检索的另外两栏在结果返回后发生变化。")


async def wait_for_miit_suggestions_stably_closed(
    page,
    timeout_ms: int = 6000,
) -> dict:
    """
    要求所有联想词浮层连续多次保持关闭，而不是只在某一瞬间隐藏。
    """
    max_polls = max(
        MIIT_SUGGESTION_CLOSED_REQUIRED_POLLS,
        timeout_ms // MIIT_SUGGESTION_CLOSED_POLL_MS,
    )
    closed_polls = 0
    last_state: dict = {}

    for _ in range(max_polls):
        last_state = await get_miit_result_state(page)
        suggestions_are_closed = not (
            last_state.get("autocomplete_visible")
            or last_state.get("history_visible")
        )

        if suggestions_are_closed:
            closed_polls += 1
        else:
            closed_polls = 0

        if closed_polls >= MIIT_SUGGESTION_CLOSED_REQUIRED_POLLS:
            return last_state

        await page.wait_for_timeout(MIIT_SUGGESTION_CLOSED_POLL_MS)

    raise RuntimeError(
        "工信部联想词浮层没有持续保持关闭状态。"
    )


async def dismiss_miit_suggestions(page) -> dict:
    """
    在页面完全稳定后关闭联想词，并防止异步建议再次弹回。

    官网可能在第一次 Escape 之后才返回联想请求，因此每次处理会
    等待一次潜在的重新弹出，再次关闭，并把焦点移到无联想功能的
    “完整关键词”输入框。
    """
    search_input = page.locator(MIIT_SEARCH_INPUT_SELECTOR)
    exact_keyword_input = page.locator(MIIT_EXACT_KEYWORD_SELECTOR)
    errors: list[str] = []

    for attempt in range(1, MIIT_SUGGESTION_DISMISS_ATTEMPTS + 1):
        try:
            # 第一次关闭当前浮层；等待迟到的联想请求有机会返回。
            await search_input.press("Escape")
            await page.wait_for_timeout(MIIT_SUGGESTION_REOPEN_WAIT_MS)

            # 若联想词异步弹回，第二次 Escape 会在数据已返回后关闭它。
            await search_input.press("Escape")

            # 将焦点移出顶部输入框，防止它继续触发联想请求。
            await exact_keyword_input.focus(timeout=3000)
            await page.keyboard.press("Escape")
            try:
                await exact_keyword_input.blur(timeout=3000)
            except TypeError:
                await exact_keyword_input.blur()

            return await wait_for_miit_suggestions_stably_closed(
                page,
                timeout_ms=6000,
            )

        except Exception as exc:
            errors.append(
                f"第 {attempt} 次：{type(exc).__name__}: {exc}"
            )

    raise RuntimeError(
        "工信部联想词浮层连续关闭失败：" + "；".join(errors)
    )


async def settle_miit_page_for_screenshot(page, keyword: str) -> dict:
    """
    等待结果和联想词浮层都稳定后，再给页面 2 秒视觉缓冲。
    """
    result_state = await wait_for_miit_result_state(
        page=page,
        keyword=keyword,
        timeout_ms=30000,
    )

    await ensure_miit_advanced_search_visible(page, keyword)

    # 先让企业结果、文字、图片和布局完成重排。联想词放到最后关闭，
    # 避免阿里巴巴这类有建议词的查询在缓冲期间再次弹出。
    await page.wait_for_timeout(MIIT_SCREENSHOT_SETTLE_MS)

    # 固定缓冲结束后再做一次连续稳定校验，防止迟到的空白入口请求
    # 在最后两秒内改写首家企业的结果。
    final_state = await wait_for_miit_state_stability(
        page,
        keyword=keyword,
        timeout_ms=10000,
    )

    await ensure_miit_advanced_search_visible(page, keyword)

    # 页面和企业结果完全稳定后，最后一刻关闭联想词，并确认它连续
    # 1.5 秒没有重新弹出。
    final_state = await dismiss_miit_suggestions(page)

    if final_state["autocomplete_visible"] or final_state["history_visible"]:
        raise RuntimeError("工信部联想词浮层仍未持续保持关闭。")

    if not final_state["advanced_search_open"]:
        raise RuntimeError("工信部高级检索区域在截图前意外收起。")

    if final_state["exact_keyword"].strip() != keyword.strip():
        raise RuntimeError("工信部完整关键词在截图前发生变化。")

    if not is_miit_terminal_state(final_state, keyword):
        raise RuntimeError("工信部截图前的结果并非当前企业检索结果。")

    return final_state


async def capture_miit_full_screen_with_retry(
    page,
    screenshot_path: Path,
) -> int:
    """
    对 macOS 首次整屏截图的瞬时失败进行有限重试。

    返回实际成功的尝试次数。
    """
    errors: list[str] = []

    for attempt in range(1, MIIT_SCREEN_CAPTURE_ATTEMPTS + 1):
        try:
            capture_full_screen_with_system_clock(screenshot_path)
            return attempt
        except Exception as exc:
            errors.append(f"第 {attempt} 次：{type(exc).__name__}: {exc}")

            if attempt >= MIIT_SCREEN_CAPTURE_ATTEMPTS:
                break

            await page.bring_to_front()
            await page.wait_for_timeout(MIIT_SCREEN_CAPTURE_RETRY_MS)

    raise RuntimeError(
        "工信部整屏截图连续失败：" + "；".join(errors)
    )


async def search_single_company(
    page,
    company_name: str,
    index: int,
    total: int,
    output_dir: Path,
) -> tuple[SearchRecord, str]:
    """
    在工信部统一检索平台检索一家企业并截图。
    """
    screenshot_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        MIIT_OUTPUT_NAME,
    )
    failure_screenshot_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        MIIT_OUTPUT_NAME,
        detail="失败现场_网页",
    )

    record = SearchRecord(
        index=index,
        site_name=MIIT_SITE_NAME,
        keyword=company_name,
        screenshot_file=screenshot_path.name,
        extra_fields={
            "检索模块": "统一检索平台",
            "检索方式": "高级检索-完整关键词",
            "结果状态": "",
            "结果总数": "",
            "当前页可见结果数": "",
            "备注": "",
        },
    )

    try:
        await page.bring_to_front()

        attempt_errors: list[Exception] = []
        retried_advanced_search = False

        for attempt in range(1, 3):
            try:
                result_state = await run_miit_advanced_search_once(
                    page,
                    company_name,
                )

                await restore_browser_window(page)
                await page.bring_to_front()

                # 把“结果稳定、联想词收起、高级检索保持展开”纳入同一次
                # 检索尝试。任一晚到的页面更新都会触发完整重试。
                result_state = await settle_miit_page_for_screenshot(
                    page,
                    company_name,
                )
                break

            except Exception as attempt_error:
                attempt_errors.append(attempt_error)

                if attempt >= 2:
                    first_error, retry_error = attempt_errors
                    raise RuntimeError(
                        "工信部高级检索连续两次未稳定："
                        f"首次 {type(first_error).__name__}: {first_error}；"
                        f"重试 {type(retry_error).__name__}: {retry_error}"
                    ) from retry_error

                retried_advanced_search = True

        screenshot_attempts = await capture_miit_full_screen_with_retry(
            page,
            screenshot_path,
        )

        has_results = result_state["visible_result_count"] > 0
        result_status = "有检索结果" if has_results else "明确无结果"
        search_note = (
            "首次未及时返回，已完整重做一次高级检索；"
            "截图前已验证结果稳定、收起联想词并等待 2 秒。"
            if retried_advanced_search
            else (
                "已等待空白入口完成并执行高级检索；截图前已验证"
                "结果稳定、收起联想词并等待 2 秒。"
            )
        )

        if screenshot_attempts > 1:
            search_note += f"整屏截图第 {screenshot_attempts} 次尝试成功。"

        record.set_extra(
            结果状态=result_status,
            结果总数=result_state["total"],
            当前页可见结果数=result_state["visible_result_count"],
            备注=search_note,
        )
        record.mark_success(
            page_title=await page.title(),
            url=page.url,
        )

        status_text = (
            f"【{index}/{total}】{company_name}：成功 - {result_status}"
        )

    except Exception as exc:
        record.mark_failed(exc)
        record.set_extra(
            备注=(
                f"检索失败：{type(exc).__name__}: {exc}"
            )
        )
        status_text = (
            f"【{index}/{total}】{company_name}：失败 - {exc}"
        )

        # 失败时保留网页现场用于排障，并在文件名中明确标注，避免
        # 把没有浏览器外框和电脑时间的网页图误当成标准证据截图。
        try:
            await capture_page_screenshot(
                page=page,
                path=failure_screenshot_path,
                full_page=True,
            )
            record.screenshot_file = failure_screenshot_path.name
        except Exception as screenshot_error:
            record.screenshot_file = ""
            print(
                "工信部失败现场截图保存失败："
                f"{screenshot_error}"
            )

    return record, status_text


async def run_miit_search_batch_with_page(
    page,
    company_names_text: str,
):
    """
    工信部统一检索平台批量检索入口。
    """
    company_names = parse_keywords(company_names_text)

    if not company_names:
        return None, None, "请输入公司名称。"

    # 固定保存到 Octo 项目内部 output，Gradio 可以安全返回文件。
    output_dir = create_batch_output_dir(MIIT_OUTPUT_NAME)

    records: list[SearchRecord] = []
    statuses: list[str] = []

    for index, company_name in enumerate(company_names, start=1):
        record, status_text = await search_single_company(
            page=page,
            company_name=company_name,
            index=index,
            total=len(company_names),
            output_dir=output_dir,
        )
        records.append(record)
        statuses.append(status_text)

    excel_path = write_records_to_excel(
        records=records,
        excel_path=output_dir / "工信部批量检索记录.xlsx",
    )
    zip_path = archive_output_dir(output_dir, include_root=True)

    success_count = sum(
        record.status == "成功"
        for record in records
    )
    failed_count = len(records) - success_count

    message = (
        "工信部批量检索完成。\n"
        f"共处理：{len(records)} 家公司\n"
        f"成功：{success_count} 家\n"
        f"失败：{failed_count} 家\n"
        f"保存目录：{output_dir}\n"
        f"压缩包：{zip_path}\n\n"
        + "\n".join(statuses)
    )

    return zip_path, excel_path, message
