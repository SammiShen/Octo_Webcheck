import gradio as gr
from pathlib import Path
from playwright.async_api import async_playwright
import asyncio
import base64
from html import escape
import mimetypes
import os
import shutil
import subprocess
import sys
import urllib.request
from config import CREDIT_CHINA_CONFIG
from runners.common.browser_manager import build_cdp_browser_command
from runners.judicial.wenshu_runner import (
    COURT_URL,
    run_court_search_with_page,
    run_court_search_batch_with_page,
)
from runners.judicial.zhixing_runner import (
    ZX_URL,
    ZX_FALLBACK_URL,
    run_zx_human_batch_with_page,
    save_current_zx_page,
)
from datetime import datetime
from runners.regulatory.cac_runner import (
    CAC_URL,
    run_cac_search_batch_with_page,
)
from runners.miit_runner import MIIT_URL, run_miit_search_batch_with_page
from runners.enterprise.credit_china_runner import (
    CREDIT_CHINA_URL,
    GOVERNMENT_PROCUREMENT_LABEL,
    export_government_procurement_dom_diagnostic,
    prepare_credit_china_page,
    prepare_government_procurement_page,
    run_credit_china_search_batch_with_page,
)
from runners.common.runner_utils import parse_keywords
from runners.enterprise.gsxt_batch_state import load_latest_gsxt_batch
from runners.enterprise.gsxt_runner import (
    export_gsxt_batch,
    export_gsxt_dom_diagnostic,
    run_gsxt_penalty_batch_with_page,
)
from runners.enterprise.gsxt_home_health import (
    GsxtUserPageSelectionError,
    GsxtHomeState,
    adopt_user_gsxt_home_page,
    check_current_gsxt_home,
)
from runners.securities.csrc_public_runner import (
    CSRC_URL,
    prepare_csrc_home,
    run_csrc_search_batch_with_page,
)
from runners.securities.csrc_shixin_runner import (
    CSRC_DISHONEST_URL,
    prepare_csrc_dishonest_home,
    run_csrc_dishonest_batch_with_page,
)
from site_registry import (
    DISHONEST_JUDGMENT_DEBTORS,
    EXECUTION_DISCLOSURE_TASK,
    GOVERNMENT_PROCUREMENT_BLACKLIST,
    SERIOUS_DISHONEST_ENTITIES,
    build_query_plan,
    normalize_credit_china_checks,
)
from ui_dashboard import (
    DashboardSnapshot,
    read_project_version,
    render_company_counter,
    render_metric_cards,
    render_progress,
    render_task_state,
    snapshot_from_status,
)

COURT_URL = "https://wenshu.court.gov.cn/"



PROJECT_ROOT = Path(__file__).resolve().parent
PROFILE_ROOT = PROJECT_ROOT / "browser_profiles"
ASSETS_DIR = PROJECT_ROOT / "assets"
UI_CSS_PATH = ASSETS_DIR / "styles.css"
UI_CSS = (
    UI_CSS_PATH.read_text(encoding="utf-8")
    if UI_CSS_PATH.exists()
    else ""
)
APP_VERSION = read_project_version(PROJECT_ROOT)

COURT_PROFILE_DIR = PROFILE_ROOT / "court_profile"
CHROME_DEBUG_PROFILE_DIR = PROFILE_ROOT / "chrome_debug_profile"
CREDIT_CHINA_PROFILE_DIR = PROFILE_ROOT / "credit_china_chrome_profile"
GSXT_PROFILE_DIR = PROFILE_ROOT / "gsxt_edge_profile"
CSRC_PROFILE_DIR = PROFILE_ROOT / "csrc_chrome_profile"
CSRC_DISHONEST_PROFILE_DIR = (
    PROFILE_ROOT / "csrc_shixin_chrome_profile"
)



# 自动创建浏览器配置目录
for profile_dir in (
    COURT_PROFILE_DIR,
    CHROME_DEBUG_PROFILE_DIR,
    CREDIT_CHINA_PROFILE_DIR,
    GSXT_PROFILE_DIR,
    CSRC_PROFILE_DIR,
    CSRC_DISHONEST_PROFILE_DIR,
):
    profile_dir.mkdir(parents=True, exist_ok=True)

_pw = None
_task_start_time = None
_last_court_message = ""
_last_zx_message = ""

_court_context = None
_court_page = None

_zx_context = None
_zx_page = None
_zx_browser = None
_zx_chrome_process = None

_cac_context = None
_cac_page = None
_last_cac_message = ""

_miit_context = None
_miit_page = None
_last_miit_message = ""

_credit_china_context = None
_credit_china_page = None
_credit_china_browser = None
_credit_china_chrome_process = None
_last_credit_china_message = ""
_credit_china_manual_event = None
_credit_china_manual_company = ""
_credit_china_manual_loop = None
_credit_china_manual_action = ""
_credit_china_run_lock = None
_credit_china_diagnostic_file = None

_gsxt_browser = None
_gsxt_context = None
_gsxt_page = None
_gsxt_edge_process = None
_gsxt_page_ready = False
_gsxt_login_confirmed = False
_gsxt_run_lock = None
_gsxt_diagnostic_file = None
_gsxt_diagnostic_session = None

_csrc_browser = None
_csrc_context = None
_csrc_page = None
_csrc_chrome_process = None
_csrc_run_lock = None
_last_csrc_message = ""

_csrc_dishonest_browser = None
_csrc_dishonest_context = None
_csrc_dishonest_page = None
_csrc_dishonest_chrome_process = None
_csrc_dishonest_run_lock = None
_last_csrc_dishonest_message = ""

CREDIT_CHINA_ENABLED = bool(CREDIT_CHINA_CONFIG.get("enabled", False))
CREDIT_CHINA_CHECKS = normalize_credit_china_checks(
    CREDIT_CHINA_CONFIG.get("checks", [])
)

def to_gradio_file(value):
    if value is None:
        return None
    return str(Path(value).resolve())


# =========================
# 裁判文书网
# =========================
async def open_login_browser():
    global _pw, _court_context, _court_page

    if _court_context is not None and _court_page is not None:
        try:
            if not _court_page.is_closed():
                await _court_page.bring_to_front()
                return "裁判文书网浏览器已经打开，请直接登录或检索。"
        except Exception:
            pass

    if _pw is None:
        _pw = await async_playwright().start()

    try:
        _court_context = await _pw.chromium.launch_persistent_context(
            user_data_dir=COURT_PROFILE_DIR,
            headless=False,
            viewport={"width": 1440, "height": 1000},
            locale="zh-CN",
            ignore_https_errors=True,
        )

        _court_page = await _court_context.new_page()
        await _court_page.goto(
            COURT_URL,
            wait_until="domcontentloaded",
            timeout=60000
        )

        return "已打开裁判文书网。请在弹出的浏览器中登录，登录后不要关闭浏览器，直接开始检索。"

    except Exception as e:
        return f"打开裁判文书网失败：{type(e).__name__}: {e}"

async def confirm_login():
    global _court_page

    if _court_page is None:
        return "请先点击「打开裁判文书网登录页面」。"

    try:
        if _court_page.is_closed():
            return "裁判文书网页面已经关闭，请重新打开登录页面。"
    except Exception:
        pass

    return "已确认。请不要关闭浏览器，直接输入公司名称检索。"


async def search_court_company(company_names_text):
    global _task_start_time, _last_court_message

    if _task_start_time is None:
        _task_start_time = datetime.now()

    global _court_page

    if not company_names_text or not company_names_text.strip():
        return None, None, "请输入公司名称。"

    if _court_page is None:
        return None, None, "请先点击「打开裁判文书网登录页面」，登录后再检索。"

    try:
        zip_path, excel_path, message = await run_court_search_batch_with_page(
            _court_page,
            company_names_text.strip()
        )

        _last_court_message = str(message)
        return (
            to_gradio_file(zip_path),
            to_gradio_file(excel_path),
            str(message)
        )

    except Exception as e:
        _last_court_message = f"裁判文书网检索失败：{type(e).__name__}: {e}"
        return None, None, f"裁判文书网检索失败：{type(e).__name__}: {e}"


# =========================
# 中国执行信息公开网
# =========================

CDP_HOST = "127.0.0.1"
CDP_PORT = 9222
CDP_URL = f"http://{CDP_HOST}:{CDP_PORT}"
CREDIT_CHINA_CDP_PORT = 9777
CREDIT_CHINA_CDP_URL = (
    f"http://{CDP_HOST}:{CREDIT_CHINA_CDP_PORT}"
)
GSXT_CDP_PORT = 9444
GSXT_CDP_URL = f"http://{CDP_HOST}:{GSXT_CDP_PORT}"
CSRC_CDP_PORT = 9555
CSRC_CDP_URL = f"http://{CDP_HOST}:{CSRC_CDP_PORT}"
CSRC_DISHONEST_CDP_PORT = 9666
CSRC_DISHONEST_CDP_URL = (
    f"http://{CDP_HOST}:{CSRC_DISHONEST_CDP_PORT}"
)


def find_system_chrome_executable():
    """查找系统安装的 Google Chrome，不使用 Playwright 内置 Chromium。"""
    candidates = []

    if sys.platform == "darwin":
        candidates.extend(
            [
                Path(
                    "/Applications/Google Chrome.app/Contents/MacOS/"
                    "Google Chrome"
                ),
                Path.home()
                / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            ]
        )
    elif sys.platform == "win32":
        for environment_name in (
            "PROGRAMFILES",
            "PROGRAMFILES(X86)",
            "LOCALAPPDATA",
        ):
            environment_root = os.environ.get(environment_name)
            if environment_root:
                candidates.append(
                    Path(environment_root)
                    / "Google/Chrome/Application/chrome.exe"
                )
    else:
        for executable_name in (
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
        ):
            executable_path = shutil.which(executable_name)
            if executable_path:
                candidates.append(Path(executable_path))

    return next((path for path in candidates if path.exists()), None)


def find_system_edge_executable():
    """查找系统安装的 Microsoft Edge，供 GSXT 模块单独使用。"""
    candidates = []

    if sys.platform == "darwin":
        candidates.extend(
            [
                Path(
                    "/Applications/Microsoft Edge.app/Contents/MacOS/"
                    "Microsoft Edge"
                ),
                Path.home()
                / "Applications/Microsoft Edge.app/Contents/MacOS/"
                "Microsoft Edge",
            ]
        )
    elif sys.platform == "win32":
        for environment_name in (
            "PROGRAMFILES(X86)",
            "PROGRAMFILES",
            "LOCALAPPDATA",
        ):
            environment_root = os.environ.get(environment_name)
            if environment_root:
                candidates.append(
                    Path(environment_root)
                    / "Microsoft/Edge/Application/msedge.exe"
                )
    else:
        for executable_name in (
            "microsoft-edge",
            "microsoft-edge-stable",
            "msedge",
        ):
            executable_path = shutil.which(executable_name)
            if executable_path:
                candidates.append(Path(executable_path))

    return next((path for path in candidates if path.exists()), None)


def is_cdp_endpoint_ready(cdp_url: str):
    try:
        local_opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({})
        )
        with local_opener.open(
            f"{cdp_url}/json/version",
            timeout=1,
        ) as response:
            return response.status == 200
    except Exception:
        return False


def is_cdp_ready():
    return is_cdp_endpoint_ready(CDP_URL)


async def wait_for_cdp_ready(timeout_seconds=20):
    attempts = max(1, int(timeout_seconds * 2))

    for _ in range(attempts):
        if await asyncio.to_thread(is_cdp_ready):
            return True
        await asyncio.sleep(0.5)

    return False


async def wait_for_cdp_endpoint_ready(
    cdp_url: str,
    timeout_seconds: int = 20,
):
    attempts = max(1, int(timeout_seconds * 2))

    for _ in range(attempts):
        if await asyncio.to_thread(is_cdp_endpoint_ready, cdp_url):
            return True
        await asyncio.sleep(0.5)

    return False


async def open_zx_browser():
    global _pw, _zx_browser, _zx_context, _zx_page, _zx_chrome_process

    if _pw is None:
        _pw = await async_playwright().start()

    # 浏览器已经打开时直接复用，避免重复占用同一个持久化资料目录。
    if _zx_page is not None:
        try:
            if (
                not _zx_page.is_closed()
                and "zxgk.court.gov.cn" in _zx_page.url
            ):
                await _zx_page.bring_to_front()
                return (
                    "执行信息公开网浏览器已经打开。\n"
                    f"当前页面：{_zx_page.url}\n"
                    "可以继续半自动批量检索。"
                )
        except Exception:
            _zx_page = None

    # 执行网会对 Playwright 自带 Chromium 返回白页，因此改用系统 Chrome。
    # Chrome 通过只监听本机的调试端口启动，Octo 再接管页面用于填表和截图。
    if not await asyncio.to_thread(is_cdp_ready):
        chrome_executable = find_system_chrome_executable()

        if chrome_executable is None:
            return (
                "没有找到系统 Google Chrome。请先确认 Chrome 已安装，"
                "再重新点击「打开执行信息公开网」。"
            )

        try:
            _zx_chrome_process = subprocess.Popen(
                [
                    str(chrome_executable),
                    f"--remote-debugging-address={CDP_HOST}",
                    f"--remote-debugging-port={CDP_PORT}",
                    f"--user-data-dir={CHROME_DEBUG_PROFILE_DIR}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--new-window",
                    ZX_URL,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            return f"启动系统 Google Chrome 失败：{type(exc).__name__}: {exc}"

        if not await wait_for_cdp_ready(timeout_seconds=20):
            return (
                "系统 Google Chrome 已尝试启动，但 Octo 没有连接到浏览器。\n"
                "请关闭刚弹出的执行网窗口后再试一次；"
                "如果仍失败，把 Terminal 最后几行发给我。"
            )

    browser_is_connected = False
    if _zx_browser is not None:
        try:
            browser_is_connected = _zx_browser.is_connected()
        except Exception:
            browser_is_connected = False

    if not browser_is_connected:
        try:
            _zx_browser = await _pw.chromium.connect_over_cdp(CDP_URL)
        except Exception as exc:
            _zx_browser = None
            _zx_context = None
            _zx_page = None
            return f"Octo 连接系统 Google Chrome 失败：{type(exc).__name__}: {exc}"

    if not _zx_browser.contexts:
        return "已连接系统 Google Chrome，但没有找到可用的浏览器窗口。"

    _zx_context = _zx_browser.contexts[0]
    context_pages = [
        page
        for page in _zx_context.pages
        if not page.is_closed()
    ]

    target_page = next(
        (
            page
            for page in context_pages
            if "zxgk.court.gov.cn" in page.url
        ),
        None,
    )

    if target_page is None:
        if context_pages:
            target_page = context_pages[0]
        else:
            target_page = await _zx_context.new_page()

    async def try_open_zx_url(page, url: str):
        response = await page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=60000,
        )

        await page.wait_for_timeout(5000)

        status = response.status if response else None

        try:
            body_text = await page.locator("body").inner_text(timeout=5000)
        except Exception:
            body_text = ""

        return {
            "url": page.url,
            "status": status,
            "body_text": body_text.strip(),
        }

    primary_result = None
    fallback_result = None

    try:
        primary_result = await try_open_zx_url(
            target_page,
            ZX_URL,
        )
    except Exception as exc:
        print(f"打开被执行人查询页失败：{exc}")

    # 页面返回 403、其他错误状态，或者整个 body 为空时，
    # 再尝试综合查询入口。
    primary_failed = (
        primary_result is None
        or (
            primary_result["status"] is not None
            and primary_result["status"] >= 400
        )
        or not primary_result["body_text"]
    )

    if primary_failed:
        try:
            fallback_result = await try_open_zx_url(
                target_page,
                ZX_FALLBACK_URL,
            )
        except Exception as exc:
            print(f"打开执行网综合查询页失败：{exc}")

        fallback_failed = (
            fallback_result is None
            or (
                fallback_result["status"] is not None
                and fallback_result["status"] >= 400
            )
            or not fallback_result["body_text"]
        )

        if fallback_failed:
            primary_status = (
                primary_result["status"]
                if primary_result
                else "无响应"
            )

            fallback_status = (
                fallback_result["status"]
                if fallback_result
                else "无响应"
            )

            _zx_page = target_page

            return (
                "浏览器已经成功启动，但执行信息公开网页面未正常返回内容。\n"
                f"被执行人查询页状态：{primary_status}\n"
                f"综合查询页状态：{fallback_status}\n\n"
                "这通常是网站访问限制或当前网络环境导致的，"
                "不是 Chrome 启动失败。"
            )

    _zx_page = target_page
    await _zx_page.bring_to_front()

    return (
        "已使用系统 Google Chrome 打开执行信息公开网。\n"
        f"当前页面：{_zx_page.url}\n"
        "可以点击「开始执行网半自动批量检索」。"
    )


async def capture_zx_page(company_names_text):
    global _zx_page

    if _zx_page is None:
        return None, None, "请先点击「打开执行信息公开网」。"

    company_name = "执行信息公开网"
    if company_names_text and company_names_text.strip():
        company_name = company_names_text.strip()

    try:
        zip_path, excel_path, message = await save_current_zx_page(
            _zx_page,
            company_name
        )

        return (
            to_gradio_file(zip_path),
            to_gradio_file(excel_path),
            str(message)
        )

    except Exception as e:
        return None, None, f"执行信息公开网页面截图失败：{type(e).__name__}: {e}"

async def run_zx_human_batch(company_names_text):
    global _zx_page, _task_start_time, _last_zx_message

    if _task_start_time is None:
        _task_start_time = datetime.now()

    if _zx_page is None:
        return None, None, "请先点击「打开执行信息公开网」。"

    if not company_names_text or not company_names_text.strip():
        return None, None, "请输入公司名称。"

    try:
        zip_path, excel_path, message = await run_zx_human_batch_with_page(
            _zx_page,
            company_names_text.strip(),
            wait_seconds=120,
            screenshot_delay_seconds=3,
        )

        _last_zx_message = str(message)
        return (
            to_gradio_file(zip_path),
            to_gradio_file(excel_path),
            str(message)
        )

    except Exception as e:
        _last_zx_message = f"执行信息公开网半自动批量检索失败：{type(e).__name__}: {e}"
        return None, None, f"执行信息公开网半自动批量检索失败：{type(e).__name__}: {e}"

#国家网信办
async def open_cac_browser():
    global _pw, _cac_context, _cac_page

    if _pw is None:
        _pw = await async_playwright().start()

    _cac_context = await _pw.chromium.launch_persistent_context(
        user_data_dir="cac_profile",
        headless=False,
        viewport={"width": 1440, "height": 1000},
        locale="zh-CN",
        ignore_https_errors=True,
    )

    _cac_page = await _cac_context.new_page()
    await _cac_page.goto(CAC_URL, wait_until="domcontentloaded", timeout=60000)

    return "已打开国家网信办网站，可以开始检索。"


async def search_cac_keywords(company_names_text):
    global _cac_context, _cac_page, _task_start_time, _last_cac_message

    if _task_start_time is None:
        _task_start_time = datetime.now()

    if _cac_page is None or _cac_context is None:
        return None, None, "请先点击「打开国家网信办」。"

    try:
        zip_path, excel_path, message = await run_cac_search_batch_with_page(
            _cac_context,
            _cac_page,
            company_names_text.strip()
        )

        _last_cac_message = str(message)

        return to_gradio_file(zip_path), to_gradio_file(excel_path), str(message)

    except Exception as e:
        _last_cac_message = f"国家网信办检索失败：{type(e).__name__}: {e}"
        return None, None, _last_cac_message

#工信部
async def open_miit_browser():
    global _pw, _miit_context, _miit_page

    if _pw is None:
        _pw = await async_playwright().start()

    _miit_context = await _pw.chromium.launch_persistent_context(
        user_data_dir="miit_profile",
        headless=False,
        viewport={"width": 1440, "height": 1000},
        locale="zh-CN",
        ignore_https_errors=True,
    )

    _miit_page = await _miit_context.new_page()
    await _miit_page.goto(MIIT_URL, wait_until="domcontentloaded", timeout=60000)

    return (
        "已打开工信部统一检索平台。Octo 将自动展开高级检索，"
        "并把公司名填写到「包含以下完整关键词」。"
    )


async def search_miit_company(company_names_text):
    global _miit_page, _task_start_time, _last_miit_message

    if _task_start_time is None:
        _task_start_time = datetime.now()

    if _miit_page is None:
        return None, None, "请先点击「打开工信部」。"

    if not company_names_text or not company_names_text.strip():
        return None, None, "请输入公司名称。"

    try:
        zip_path, excel_path, message = await run_miit_search_batch_with_page(
            _miit_page,
            company_names_text.strip()
        )

        _last_miit_message = str(message)

        return (
            to_gradio_file(zip_path),
            to_gradio_file(excel_path),
            str(message)
        )

    except Exception as e:
        _last_miit_message = f"工信部检索失败：{type(e).__name__}: {e}"
        return None, None, _last_miit_message


# =========================
# 信用中国查询组
# =========================
async def open_credit_china_browser(
    check_type: str = SERIOUS_DISHONEST_ENTITIES,
):
    global _pw, _credit_china_browser, _credit_china_context
    global _credit_china_page, _credit_china_chrome_process
    global _credit_china_diagnostic_file

    if not CREDIT_CHINA_ENABLED:
        return "信用中国查询组已在 config.py 中关闭。"

    if _pw is None:
        _pw = await async_playwright().start()

    if not await asyncio.to_thread(
        is_cdp_endpoint_ready,
        CREDIT_CHINA_CDP_URL,
    ):
        try:
            chrome_executable = find_system_chrome_executable()
            if chrome_executable is None:
                return (
                    "没有找到系统 Google Chrome。请确认 Chrome 已安装在应用"
                    "程序文件夹中，再重新点击「打开信用中国」。"
                )

            _credit_china_chrome_process = subprocess.Popen(
                build_cdp_browser_command(
                    executable=chrome_executable,
                    host=CDP_HOST,
                    port=CREDIT_CHINA_CDP_PORT,
                    profile_dir=CREDIT_CHINA_PROFILE_DIR,
                    initial_url="https://www.creditchina.gov.cn/",
                ),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            return (
                "启动信用中国专用 Google Chrome 失败："
                f"{type(exc).__name__}: {exc}"
            )

        if not await wait_for_cdp_endpoint_ready(
            CREDIT_CHINA_CDP_URL,
            timeout_seconds=20,
        ):
            return (
                "信用中国专用 Google Chrome 已尝试启动，但 Octo 未能连接"
                "浏览器。\n请彻底退出刚弹出的专用 Chrome 窗口后再试一次；"
                "如果仍失败，把 Terminal 最后几行发给我。"
            )

    browser_is_connected = False
    if _credit_china_browser is not None:
        try:
            browser_is_connected = _credit_china_browser.is_connected()
        except Exception:
            browser_is_connected = False

    if not browser_is_connected:
        try:
            _credit_china_browser = await _pw.chromium.connect_over_cdp(
                CREDIT_CHINA_CDP_URL
            )
        except Exception as exc:
            _credit_china_browser = None
            _credit_china_context = None
            _credit_china_page = None
            return (
                "Octo 接管信用中国专用 Google Chrome 失败："
                f"{type(exc).__name__}: {exc}"
            )

    if not _credit_china_browser.contexts:
        return "已连接信用中国专用 Chrome，但没有找到可用的浏览器窗口。"

    _credit_china_context = _credit_china_browser.contexts[0]
    available_pages = [
        page
        for page in _credit_china_context.pages
        if not page.is_closed()
    ]
    _credit_china_page = next(
        (
            page
            for page in available_pages
            if "creditchina.gov.cn" in page.url
        ),
        None,
    )
    if _credit_china_page is None:
        _credit_china_page = (
            available_pages[0]
            if available_pages
            else await _credit_china_context.new_page()
        )

    try:
        await _credit_china_page.bring_to_front()
        if check_type == GOVERNMENT_PROCUREMENT_BLACKLIST:
            response_status = await prepare_government_procurement_page(
                _credit_china_page
            )
            target_label = GOVERNMENT_PROCUREMENT_LABEL
        else:
            response_status = await prepare_credit_china_page(
                _credit_china_page
            )
            target_label = "严重失信主体名单查询"
        response_note = (
            f"信用中国首页返回 HTTP {response_status}，"
            "但目标查询页结构已完整验证，"
            "可以继续使用。\n"
            if response_status is not None and response_status >= 400
            else ""
        )

        return (
            response_note +
            "已接管信用中国专用 Google Chrome，并从官网首页依次点击“信息公示”与"
            f"“{target_label}”，并进入目标查询页。"
            "Octo 只在结果明确且稳定时记录 HIT/NO_HIT；"
            "验证码由你在 Chrome 中人工完成，完成后程序自动检测并续跑，"
            "无需返回 Gradio 确认。"
        )
    except Exception as exc:
        diagnostic_note = ""
        if check_type == GOVERNMENT_PROCUREMENT_BLACKLIST:
            try:
                _credit_china_diagnostic_file = (
                    await export_government_procurement_dom_diagnostic(
                        _credit_china_page
                    )
                )
                diagnostic_note = (
                    "\n已生成只读页面结构诊断文件，请下载后发给 Roger："
                    f"{_credit_china_diagnostic_file}"
                )
            except Exception as diagnostic_exc:
                _credit_china_diagnostic_file = None
                diagnostic_note = (
                    "\n页面结构诊断导出也失败："
                    f"{type(diagnostic_exc).__name__}: {diagnostic_exc}"
                )
        return (
            f"打开信用中国失败：{type(exc).__name__}: {exc}"
            f"{diagnostic_note}"
        )


async def open_credit_china_serious_browser():
    return await open_credit_china_browser(SERIOUS_DISHONEST_ENTITIES)


async def open_credit_china_procurement_browser():
    global _credit_china_diagnostic_file
    _credit_china_diagnostic_file = None
    message = await open_credit_china_browser(
        GOVERNMENT_PROCUREMENT_BLACKLIST,
    )
    return message, to_gradio_file(_credit_china_diagnostic_file)


async def search_single_credit_china_check(
    company_names_text,
    check_type: str,
):
    """Gradio 单事项入口；两个模块共享浏览器但不并行操作页面。"""
    global _credit_china_run_lock, _last_credit_china_message

    empty_result = (None, None)
    if not CREDIT_CHINA_ENABLED:
        return (*empty_result, "信用中国查询组已在 config.py 中关闭。")
    if check_type not in CREDIT_CHINA_CHECKS:
        return (*empty_result, f"配置中未启用信用中国事项：{check_type}")
    if not company_names_text or not company_names_text.strip():
        return (*empty_result, "请输入公司名称。")
    if _credit_china_page is None:
        return (*empty_result, "请先点击本模块的「打开信用中国」。")

    if _credit_china_run_lock is None:
        _credit_china_run_lock = asyncio.Lock()
    if _credit_china_run_lock.locked():
        return (
            *empty_result,
            "另一个信用中国模块正在运行，请等待其完成后再开始。",
        )

    async with _credit_china_run_lock:
        try:
            zip_path, excel_path, message = (
                await run_credit_china_search_batch_with_page(
                    _credit_china_page,
                    company_names_text.strip(),
                    [check_type],
                    manual_captcha_handler=(
                        wait_for_credit_china_manual_confirmation
                    ),
                )
            )
            _last_credit_china_message = str(message)
            return (
                to_gradio_file(zip_path),
                to_gradio_file(excel_path),
                _last_credit_china_message,
            )
        except Exception as exc:
            _last_credit_china_message = (
                f"信用中国事项 {check_type} 失败："
                f"{type(exc).__name__}: {exc}"
            )
            return (*empty_result, _last_credit_china_message)


async def search_credit_china_serious(company_names_text):
    return await search_single_credit_china_check(
        company_names_text,
        SERIOUS_DISHONEST_ENTITIES,
    )


async def search_credit_china_procurement(company_names_text):
    return await search_single_credit_china_check(
        company_names_text,
        GOVERNMENT_PROCUREMENT_BLACKLIST,
    )


async def search_credit_china_company(company_names_text):
    global _task_start_time, _last_credit_china_message

    empty_result = (None, None, None, None)

    if not CREDIT_CHINA_ENABLED:
        return (*empty_result, "信用中国查询组已在 config.py 中关闭。")

    if not company_names_text or not company_names_text.strip():
        return (*empty_result, "请输入公司名称。")

    if _task_start_time is None:
        _task_start_time = datetime.now()

    plan = build_query_plan(
        credit_china_enabled=True,
        credit_china_checks=CREDIT_CHINA_CHECKS,
    )
    task_keys = {task.task_key for task in plan}
    requires_credit_china_page = any(
        check in CREDIT_CHINA_CHECKS
        for check in (
            SERIOUS_DISHONEST_ENTITIES,
            GOVERNMENT_PROCUREMENT_BLACKLIST,
        )
    )

    if requires_credit_china_page and _credit_china_page is None:
        return (*empty_result, "请先点击「打开信用中国」。")

    credit_zip = None
    credit_excel = None
    execution_zip = None
    execution_excel = None
    messages: list[str] = []

    try:
        credit_zip, credit_excel, credit_message = (
            await run_credit_china_search_batch_with_page(
                _credit_china_page,
                company_names_text.strip(),
                CREDIT_CHINA_CHECKS,
                manual_captcha_handler=(
                    wait_for_credit_china_manual_confirmation
                ),
            )
        )
        messages.append(str(credit_message))

        # 规范任务计划已经去重；即使配置重复声明该子项目，也只调用
        # 一次现有执行信息公开网 runner，不在信用中国内另写查询逻辑。
        if EXECUTION_DISCLOSURE_TASK in task_keys:
            (
                execution_zip,
                execution_excel,
                execution_message,
            ) = await run_zx_human_batch(company_names_text.strip())
            messages.append(
                "\n【复用执行信息公开网模块】\n"
                + str(execution_message)
            )

        _last_credit_china_message = "\n".join(messages)
        return (
            to_gradio_file(credit_zip),
            to_gradio_file(credit_excel),
            to_gradio_file(execution_zip),
            to_gradio_file(execution_excel),
            _last_credit_china_message,
        )
    except Exception as exc:
        _last_credit_china_message = (
            "信用中国查询组失败："
            f"{type(exc).__name__}: {exc}"
        )
        return (
            to_gradio_file(credit_zip),
            to_gradio_file(credit_excel),
            to_gradio_file(execution_zip),
            to_gradio_file(execution_excel),
            _last_credit_china_message,
        )


async def wait_for_credit_china_manual_confirmation(
    company_name: str,
    index: int,
    total: int,
) -> bool:
    """提供可选的跳过/确认控制；正常续跑由页面状态自动触发。"""
    global _credit_china_manual_event, _credit_china_manual_company
    global _credit_china_manual_loop, _credit_china_manual_action

    event = asyncio.Event()
    _credit_china_manual_event = event
    _credit_china_manual_company = company_name
    _credit_china_manual_loop = asyncio.get_running_loop()
    _credit_china_manual_action = ""

    try:
        # 5 分钟超时由 runner 的页面监测任务统一管理。结果稳定后 runner
        # 会取消本备用等待并清理状态；用户不需要返回 Gradio 点击按钮。
        await event.wait()
        return _credit_china_manual_action == "continue"
    finally:
        if _credit_china_manual_event is event:
            _credit_china_manual_event = None
            _credit_china_manual_company = ""
            _credit_china_manual_loop = None
            _credit_china_manual_action = ""


def confirm_credit_china_manual_captcha():
    """异常时手动唤醒备用控制；正常流程不需要点击。"""
    global _credit_china_manual_action

    event = _credit_china_manual_event
    loop = _credit_china_manual_loop
    company_name = _credit_china_manual_company

    if event is None or loop is None or not company_name:
        return "当前没有等待人工验证码确认的信用中国企业。"

    _credit_china_manual_action = "continue"
    loop.call_soon_threadsafe(event.set)
    return (
        f"已收到“{company_name}”的备用确认。"
        "Octo 会继续以验证码弹层和当前企业稳定结果为准；正常情况下无需"
        "使用此按钮。"
    )


def skip_credit_china_manual_captcha():
    """无法处理验证码时结束等待，当前企业保持待人工复核。"""
    global _credit_china_manual_action

    event = _credit_china_manual_event
    loop = _credit_china_manual_loop
    company_name = _credit_china_manual_company

    if event is None or loop is None or not company_name:
        return "当前没有等待人工验证码确认的信用中国企业。"

    _credit_china_manual_action = "skip"
    loop.call_soon_threadsafe(event.set)
    return f"已跳过“{company_name}”；该企业将保留为待人工复核。"


# =========================
# 中国证券监督管理委员会
# =========================
async def open_csrc_browser():
    """启动并接管独立的系统 Google Chrome 证监会窗口。"""
    global _pw, _csrc_browser, _csrc_context, _csrc_page
    global _csrc_chrome_process

    if _pw is None:
        _pw = await async_playwright().start()

    if not await asyncio.to_thread(is_cdp_endpoint_ready, CSRC_CDP_URL):
        chrome_executable = find_system_chrome_executable()
        if chrome_executable is None:
            return "没有找到系统 Google Chrome，请先安装 Chrome。"
        try:
            _csrc_chrome_process = subprocess.Popen(
                build_cdp_browser_command(
                    executable=chrome_executable,
                    host=CDP_HOST,
                    port=CSRC_CDP_PORT,
                    profile_dir=CSRC_PROFILE_DIR,
                    initial_url=CSRC_URL,
                ),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            return (
                "启动证监会专用 Google Chrome 失败："
                f"{type(exc).__name__}: {exc}"
            )

        if not await wait_for_cdp_endpoint_ready(CSRC_CDP_URL, 20):
            return (
                "证监会专用 Google Chrome 已尝试启动，但 Octo 未能连接。"
                "请彻底退出刚弹出的专用 Chrome 窗口后重试。"
            )

    try:
        browser_connected = False
        if _csrc_browser is not None:
            try:
                browser_connected = _csrc_browser.is_connected()
            except Exception:
                browser_connected = False
        if not browser_connected:
            _csrc_browser = await _pw.chromium.connect_over_cdp(CSRC_CDP_URL)
        if not _csrc_browser.contexts:
            return "已连接证监会专用 Chrome，但没有可用浏览器上下文。"

        _csrc_context = _csrc_browser.contexts[0]
        pages = [
            page
            for page in _csrc_context.pages
            if not page.is_closed()
        ]
        _csrc_page = next(
            (
                page
                for page in pages
                if "csrc.gov.cn" in str(page.url).lower()
            ),
            None,
        )
        if _csrc_page is None:
            _csrc_page = pages[0] if pages else await _csrc_context.new_page()

        await prepare_csrc_home(_csrc_page)
        await _csrc_page.bring_to_front()
        return (
            "READY：已使用系统 Google Chrome 打开中国证监会官网，并识别到"
            "右上角关键词检索框。可以开始批量检索。"
        )
    except Exception as exc:
        _csrc_page = None
        return f"打开中国证监会网站失败：{type(exc).__name__}: {exc}"


async def search_csrc_companies(company_names_text):
    """Gradio 中国证监会批量检索入口。"""
    global _csrc_run_lock, _last_csrc_message
    empty = (None, None, None)
    if not company_names_text or not company_names_text.strip():
        return (*empty, "请输入公司名称。")
    if (
        _csrc_context is None
        or _csrc_page is None
        or _csrc_page.is_closed()
    ):
        return (*empty, "请先点击「打开中国证监会网站」。")
    if _csrc_run_lock is None:
        _csrc_run_lock = asyncio.Lock()
    if _csrc_run_lock.locked():
        return (*empty, "另一个中国证监会批量任务正在运行。")

    async with _csrc_run_lock:
        try:
            zip_path, excel_path, json_path, message = (
                await run_csrc_search_batch_with_page(
                    _csrc_context,
                    _csrc_page,
                    company_names_text.strip(),
                )
            )
            _last_csrc_message = str(message)
            return (
                to_gradio_file(zip_path),
                to_gradio_file(excel_path),
                to_gradio_file(json_path),
                str(message),
            )
        except Exception as exc:
            _last_csrc_message = (
                f"中国证监会网站检索失败：{type(exc).__name__}: {exc}"
            )
            return (*empty, _last_csrc_message)


# =========================
# 中国证监会证券期货市场失信记录查询平台
# =========================
async def open_csrc_dishonest_browser():
    """启动并接管独立的系统 Google Chrome 失信查询窗口。"""
    global _pw, _csrc_dishonest_browser, _csrc_dishonest_context
    global _csrc_dishonest_page, _csrc_dishonest_chrome_process

    if _pw is None:
        _pw = await async_playwright().start()

    if not await asyncio.to_thread(
        is_cdp_endpoint_ready,
        CSRC_DISHONEST_CDP_URL,
    ):
        chrome_executable = find_system_chrome_executable()
        if chrome_executable is None:
            return "没有找到系统 Google Chrome，请先安装 Chrome。"
        try:
            _csrc_dishonest_chrome_process = subprocess.Popen(
                build_cdp_browser_command(
                    executable=chrome_executable,
                    host=CDP_HOST,
                    port=CSRC_DISHONEST_CDP_PORT,
                    profile_dir=CSRC_DISHONEST_PROFILE_DIR,
                    initial_url=CSRC_DISHONEST_URL,
                ),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            return (
                "启动证监会失信查询专用 Google Chrome 失败："
                f"{type(exc).__name__}: {exc}"
            )

        if not await wait_for_cdp_endpoint_ready(
            CSRC_DISHONEST_CDP_URL,
            20,
        ):
            return (
                "证监会失信查询专用 Google Chrome 已尝试启动，但 Octo "
                "未能连接。请彻底退出刚弹出的专用 Chrome 窗口后重试。"
            )

    try:
        browser_connected = False
        if _csrc_dishonest_browser is not None:
            try:
                browser_connected = _csrc_dishonest_browser.is_connected()
            except Exception:
                browser_connected = False
        if not browser_connected:
            _csrc_dishonest_browser = await _pw.chromium.connect_over_cdp(
                CSRC_DISHONEST_CDP_URL
            )
        if not _csrc_dishonest_browser.contexts:
            return "已连接证监会失信查询专用 Chrome，但没有可用上下文。"

        _csrc_dishonest_context = _csrc_dishonest_browser.contexts[0]
        pages = [
            page
            for page in _csrc_dishonest_context.pages
            if not page.is_closed()
        ]
        _csrc_dishonest_page = next(
            (
                page
                for page in pages
                if "neris.csrc.gov.cn/shixinchaxun" in str(page.url).lower()
            ),
            None,
        )
        if _csrc_dishonest_page is None:
            _csrc_dishonest_page = (
                pages[0]
                if pages
                else await _csrc_dishonest_context.new_page()
            )

        await prepare_csrc_dishonest_home(_csrc_dishonest_page)
        await _csrc_dishonest_page.bring_to_front()
        return (
            "READY：已使用系统 Google Chrome 打开证券期货市场失信记录"
            "查询平台，并识别到企业名称输入框。可以开始批量查询。"
        )
    except Exception as exc:
        _csrc_dishonest_page = None
        return (
            "打开证监会失信查询平台失败："
            f"{type(exc).__name__}: {exc}"
        )


async def search_csrc_dishonest_companies(company_names_text):
    """Gradio 证监会失信记录批量查询入口。"""
    global _csrc_dishonest_run_lock, _last_csrc_dishonest_message
    empty = (None, None, None)
    if not company_names_text or not company_names_text.strip():
        return (*empty, "请输入公司名称。")
    if (
        _csrc_dishonest_context is None
        or _csrc_dishonest_page is None
        or _csrc_dishonest_page.is_closed()
    ):
        return (*empty, "请先点击「打开证监会失信查询平台」。")
    if _csrc_dishonest_run_lock is None:
        _csrc_dishonest_run_lock = asyncio.Lock()
    if _csrc_dishonest_run_lock.locked():
        return (*empty, "另一个证监会失信记录批量任务正在运行。")

    async with _csrc_dishonest_run_lock:
        try:
            zip_path, excel_path, json_path, message = (
                await run_csrc_dishonest_batch_with_page(
                    _csrc_dishonest_context,
                    _csrc_dishonest_page,
                    company_names_text.strip(),
                )
            )
            _last_csrc_dishonest_message = str(message)
            return (
                to_gradio_file(zip_path),
                to_gradio_file(excel_path),
                to_gradio_file(json_path),
                str(message),
            )
        except Exception as exc:
            _last_csrc_dishonest_message = (
                "证监会失信记录批量查询失败："
                f"{type(exc).__name__}: {exc}"
            )
            return (*empty, _last_csrc_dishonest_message)


# =========================
# 国家企业信用信息公示系统
# =========================
async def open_gsxt_browser():
    global _pw, _gsxt_browser, _gsxt_context, _gsxt_page
    global _gsxt_edge_process, _gsxt_page_ready, _gsxt_login_confirmed
    global _gsxt_diagnostic_file, _gsxt_diagnostic_session

    if _gsxt_diagnostic_session is not None:
        _gsxt_diagnostic_session.detach_all()
    _gsxt_page_ready = False
    _gsxt_login_confirmed = False
    _gsxt_diagnostic_file = None
    _gsxt_diagnostic_session = None
    if _pw is None:
        _pw = await async_playwright().start()

    if not await asyncio.to_thread(is_cdp_endpoint_ready, GSXT_CDP_URL):
        edge_executable = find_system_edge_executable()
        if edge_executable is None:
            return "没有找到系统 Microsoft Edge，请先安装 Edge。", None
        try:
            _gsxt_edge_process = subprocess.Popen(
                build_cdp_browser_command(
                    executable=edge_executable,
                    host=CDP_HOST,
                    port=GSXT_CDP_PORT,
                    profile_dir=GSXT_PROFILE_DIR,
                    initial_url="about:blank",
                ),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            return (
                f"启动 GSXT 专用 Edge 失败：{type(exc).__name__}: {exc}",
                None,
            )
        if not await wait_for_cdp_endpoint_ready(GSXT_CDP_URL, 20):
            return (
                "GSXT 专用 Edge 已尝试启动，但 Octo 未能连接。请彻底退出该"
                "窗口后重试。",
                None,
            )

    try:
        if _gsxt_browser is None or not _gsxt_browser.is_connected():
            _gsxt_browser = await _pw.chromium.connect_over_cdp(GSXT_CDP_URL)
        if not _gsxt_browser.contexts:
            return "已连接 GSXT 专用 Edge，但没有可用浏览器上下文。", None
        _gsxt_context = _gsxt_browser.contexts[0]
        if not _gsxt_context.pages:
            await _gsxt_context.new_page()
        await _gsxt_context.pages[-1].bring_to_front()
        _gsxt_page = None
        return (
            "WAITING_FOR_USER_PAGE：GSXT 专用 Edge 已就绪。\n"
            "请完全由你在该 Edge 中打开网站、完成登录或人工验证，并最后"
            "停留在显示企业搜索框和查询按钮的查询首页（登录后可能位于"
            " shiming.gsxt.gov.cn）。\n"
            "准备好后点击「接管当前 GSXT 页面」。Octo 不会自动导航、刷新、"
            "填写账号密码或绕过验证。",
            None,
        )
    except Exception as exc:
        try:
            _gsxt_diagnostic_file = await export_gsxt_dom_diagnostic(
                _gsxt_page, "打开首页失败"
            )
        except Exception:
            _gsxt_diagnostic_file = None
        return (
            f"PAGE_NOT_READY：打开 GSXT 失败：{type(exc).__name__}: {exc}",
            to_gradio_file(_gsxt_diagnostic_file),
        )


async def attach_gsxt_user_page():
    global _gsxt_page
    global _gsxt_page_ready, _gsxt_login_confirmed
    global _gsxt_diagnostic_file, _gsxt_diagnostic_session

    _gsxt_login_confirmed = False
    if _gsxt_context is None:
        _gsxt_page_ready = False
        return "请先点击「启动 GSXT 专用 Edge」。", None

    try:
        adoption = await adopt_user_gsxt_home_page(
            _gsxt_context,
            _gsxt_diagnostic_session,
        )
        _gsxt_page = adoption.page
        _gsxt_diagnostic_session = adoption.diagnostic_session
        _gsxt_diagnostic_file = adoption.diagnostic_zip
        _gsxt_page_ready = adoption.health.is_ready
        if adoption.health.is_ready:
            return (
                "READY：已接管你当前打开的 GSXT 查询首页，企业搜索框和"
                "查询按钮均可见。现在请确认登录状态，再点击"
                "「我已登录，继续查询」。",
                to_gradio_file(_gsxt_diagnostic_file),
            )

        result_status = (
            "PENDING_MANUAL_REVIEW"
            if adoption.health.state in {
                GsxtHomeState.ENVIRONMENT_CHECK_FAILED,
                GsxtHomeState.LOGIN_REQUIRED,
            }
            else "QUERY_FAILED"
        )
        return (
            f"{result_status} / {adoption.health.state.value}：当前页面未通过"
            "健康检查。请在专用 Edge 中人工恢复或重新打开正确首页，再点击"
            "「接管当前 GSXT 页面」。已保存截图、HTML和诊断日志。\n"
            f"诊断：{adoption.health.detail}",
            to_gradio_file(_gsxt_diagnostic_file),
        )
    except GsxtUserPageSelectionError as exc:
        _gsxt_page = None
        _gsxt_page_ready = False
        return f"WAITING_FOR_USER_PAGE：{exc}", None
    except Exception as exc:
        _gsxt_page_ready = False
        return (
            "QUERY_FAILED：接管 GSXT 页面时发生异常："
            f"{type(exc).__name__}: {exc}",
            to_gradio_file(_gsxt_diagnostic_file),
        )


async def confirm_gsxt_login():
    global _gsxt_page_ready, _gsxt_login_confirmed
    global _gsxt_diagnostic_file, _gsxt_diagnostic_session
    if _gsxt_page is None or _gsxt_page.is_closed():
        return "请先点击「接管当前 GSXT 页面」。"
    if not _gsxt_page_ready:
        return "请先人工恢复页面，并重新点击「接管当前 GSXT 页面」。"
    try:
        health, session, diagnostic_zip = await check_current_gsxt_home(
            _gsxt_page,
            _gsxt_diagnostic_session,
            label="登录确认前复查",
        )
        _gsxt_diagnostic_session = session
        _gsxt_diagnostic_file = diagnostic_zip
        if not health.is_ready:
            _gsxt_page_ready = False
            _gsxt_login_confirmed = False
            return (
                f"{health.state.value}：首页已再次失效。请人工恢复后点击"
                "「接管当前 GSXT 页面」。"
            )
        _gsxt_login_confirmed = True
        return (
            "正式首页和企业搜索框已经验证。已记录本批次的人工登录确认；"
            "现在可以开始批量查询，确认仅对下一批任务有效。"
        )
    except Exception as exc:
        _gsxt_page_ready = False
        _gsxt_login_confirmed = False
        return (
            "当前还不能开始查询。请确认正式首页搜索框出现后点击"
            "「接管当前 GSXT 页面」。\n"
            f"页面状态：{type(exc).__name__}: {exc}"
        )


async def search_gsxt_penalties(company_names_text, progress=gr.Progress()):
    return await _run_gsxt_penalties(company_names_text, resume=False, progress=progress)


async def resume_gsxt_penalties(company_names_text, progress=gr.Progress()):
    return await _run_gsxt_penalties(company_names_text, resume=True, progress=progress)


async def _run_gsxt_penalties(company_names_text, *, resume, progress):
    global _gsxt_page_ready, _gsxt_login_confirmed, _gsxt_run_lock
    global _gsxt_diagnostic_file, _gsxt_diagnostic_session
    empty = (None, None, None)
    if _gsxt_run_lock is None:
        _gsxt_run_lock = asyncio.Lock()
    if _gsxt_run_lock.locked():
        return (*empty, "另一个 GSXT 批量任务正在运行，请等待本轮结束后再继续。")

    async with _gsxt_run_lock:
        try:
            state = None
            if resume:
                state = load_latest_gsxt_batch()
                if state is None:
                    return (*empty, "没有可继续的 GSXT 批次，请先开始一次批量查询。")
                supplied_names = parse_keywords(company_names_text or "")
                if supplied_names and supplied_names != state.company_names:
                    return (*empty, "输入清单与最近的 GSXT 批次不同。请恢复原清单，或清空输入后点击「继续」；若要查询新清单，请开始新批次。")
                company_names_text = "\n".join(state.company_names)
                if not state.pending_indices:
                    zip_path, excel_path, json_path, message = export_gsxt_batch(state)
                    return (to_gradio_file(zip_path), to_gradio_file(excel_path), to_gradio_file(json_path), message)
                # 重连或重新接管人工恢复的首页，不清空批次，也不自动登录。
                if _gsxt_context is None or _gsxt_browser is None or not _gsxt_browser.is_connected():
                    message, _ = await open_gsxt_browser()
                    if _gsxt_context is None:
                        return (*empty, message + "\n原批次进度已保留。")
                message, _ = await attach_gsxt_user_page()
                if not _gsxt_page_ready:
                    return (*empty, message + "\n原批次进度已保留；恢复查询首页后再次点击「继续」。")
            else:
                if not company_names_text or not company_names_text.strip():
                    return (*empty, "请输入公司名称。")
                if not _gsxt_login_confirmed:
                    return (*empty, "请先点击「我已登录，继续查询」。")

            if _gsxt_page is None or _gsxt_page.is_closed():
                return (*empty, "请先打开 GSXT 专用 Edge，并恢复查询首页。")
            if not _gsxt_page_ready:
                return (*empty, "GSXT 首页尚未恢复，请先完成页面健康检查。")
            health, session, diagnostic_zip = await check_current_gsxt_home(
                _gsxt_page,
                _gsxt_diagnostic_session,
                label="继续批次前复查" if resume else "批量任务启动前复查",
            )
            _gsxt_diagnostic_session = session
            _gsxt_diagnostic_file = diagnostic_zip
            if not health.is_ready:
                _gsxt_page_ready = False
                _gsxt_login_confirmed = False
                result_status = (
                    "PENDING_MANUAL_REVIEW"
                    if health.state in {
                        GsxtHomeState.ENVIRONMENT_CHECK_FAILED,
                        GsxtHomeState.LOGIN_REQUIRED,
                    }
                    else "QUERY_FAILED"
                )
                return (
                    *empty,
                    f"{result_status} / {health.state.value}：批量任务未启动。"
                    "请恢复首页后重新确认登录；已有批次进度会保留。",
                )

            _gsxt_login_confirmed = False
            zip_path, excel_path, json_path, message = await run_gsxt_penalty_batch_with_page(
                _gsxt_page,
                company_names_text.strip(),
                batch_state=state,
                progress_callback=lambda done, total, detail: progress((done, total), desc=detail),
            )
            return (
                to_gradio_file(zip_path),
                to_gradio_file(excel_path),
                to_gradio_file(json_path),
                message,
            )
        except Exception as exc:
            return (*empty, f"GSXT 批量查询失败：{type(exc).__name__}: {exc}\n已落盘的批次进度会保留。恢复查询首页后点击「继续」，不要重新开始整批。")

def get_gsxt_diagnostic_file():
    if _gsxt_diagnostic_file is None:
        return None
    return to_gradio_file(_gsxt_diagnostic_file)


# =========================
# Gradio 展示层辅助函数
# =========================

MAIN_SITE_TABS = {
    "裁判文书网": "court",
    "执行信息公开网": "execution",
    "国家网信办": "cac",
    "工信部": "miit",
    "中国证监会网站": "csrc",
    "证监会失信记录查询": "csrc-dishonest",
    "国家企业信用信息公示系统（行政处罚）": "gsxt",
}

MORE_TOOL_TABS = {
    "信用中国（严重失信主体名单查询）": "credit-serious",
    "信用中国（政府采购严重违法失信行为记录名单）": (
        "credit-procurement"
    ),
}
MORE_TOOL_CHOICES = [
    ("更多工具", "__more__"),
    *[(label, label) for label in MORE_TOOL_TABS],
]


def _brand_mark_html() -> str:
    """Use the approved local logo when supplied; otherwise show OW."""

    logo_path = ASSETS_DIR / "sir-octo-logo.png"
    if logo_path.exists():
        mime_type = mimetypes.guess_type(logo_path.name)[0] or "image/png"
        encoded = base64.b64encode(logo_path.read_bytes()).decode("ascii")
        return (
            f'<img src="data:{mime_type};base64,{encoded}" '
            'alt="Sir Octo 项目标志">'
        )
    return '<span aria-label="Octo Webcheck 品牌占位">OW</span>'


def _sidebar_html() -> str:
    icon_home = (
        '<svg viewBox="0 0 24 24" aria-hidden="true">'
        '<path d="M3 11.5 12 4l9 7.5"></path>'
        '<path d="M5.5 10.5V20h13v-9.5"></path>'
        '<path d="M9.5 20v-5h5v5"></path></svg>'
    )
    icon_grid = (
        '<svg viewBox="0 0 24 24" aria-hidden="true">'
        '<rect x="4" y="4" width="6" height="6" rx="1"></rect>'
        '<rect x="14" y="4" width="6" height="6" rx="1"></rect>'
        '<rect x="4" y="14" width="6" height="6" rx="1"></rect>'
        '<rect x="14" y="14" width="6" height="6" rx="1"></rect></svg>'
    )
    icon_batch = (
        '<svg viewBox="0 0 24 24" aria-hidden="true">'
        '<circle cx="7" cy="7" r="2.5"></circle>'
        '<circle cx="17" cy="7" r="2.5"></circle>'
        '<circle cx="7" cy="17" r="2.5"></circle>'
        '<circle cx="17" cy="17" r="2.5"></circle></svg>'
    )
    icon_file = (
        '<svg viewBox="0 0 24 24" aria-hidden="true">'
        '<path d="M6 3.5h8l4 4V20.5H6z"></path>'
        '<path d="M14 3.5v4h4M9 12h6M9 16h6"></path></svg>'
    )
    icon_settings = (
        '<svg viewBox="0 0 24 24" aria-hidden="true">'
        '<circle cx="12" cy="12" r="3"></circle>'
        '<path d="M19 12a7 7 0 0 0-.1-1l2-1.5-2-3.4-2.4 1a8 8 0 0 0-1.7-1L14.5 3h-4l-.4 3.1a8 8 0 0 0-1.7 1l-2.4-1-2 3.4L6.1 11a7 7 0 0 0 0 2L4 14.5l2 3.4 2.4-1a8 8 0 0 0 1.7 1l.4 3.1h4l.4-3.1a8 8 0 0 0 1.7-1l2.4 1 2-3.4-2.1-1.5a7 7 0 0 0 .1-1z"></path>'
        '</svg>'
    )
    return f"""
    <div class="brand-block">
      <div class="brand-mark">{_brand_mark_html()}</div>
      <div>
        <div class="brand-name">Octo Webcheck</div>
        <p class="brand-subtitle">企业合规风险智能核查平台</p>
      </div>
    </div>
    <nav class="sidebar-nav" aria-label="工作台导航">
      <div class="nav-item active" aria-current="page">{icon_home}<span>工作台</span></div>
      <div class="nav-item disabled" aria-disabled="true">{icon_grid}<span>站点管理</span><span class="nav-badge">暂未开放</span></div>
      <div class="nav-item disabled" aria-disabled="true">{icon_batch}<span>批量检索</span><span class="nav-badge">暂未开放</span></div>
      <div class="nav-item disabled" aria-disabled="true">{icon_file}<span>结果中心</span><span class="nav-badge">暂未开放</span></div>
      <div class="nav-item disabled" aria-disabled="true">{icon_settings}<span>设置中心</span><span class="nav-badge">暂未开放</span></div>
    </nav>
    """


def _sidebar_bottom_html() -> str:
    return f"""
    <div class="sidebar-bottom">
      <div class="service-card">
        <div class="service-state"><span class="service-dot"></span>服务运行正常</div>
        <div class="service-version">当前版本：{escape(APP_VERSION)}</div>
      </div>
      <div class="sidebar-note">本地运行 · 不提供虚拟账号或登录身份</div>
    </div>
    """


def _section_heading(title: str, description: str) -> str:
    return (
        '<div class="section-heading"><div>'
        f"<h2>{escape(title)}</h2><p>{escape(description)}</p>"
        "</div></div>"
    )


def _workflow_heading(site_name: str) -> str:
    return (
        '<div class="workflow-heading">'
        f"<h2>检索流程 · {escape(site_name)}</h2>"
        "<span>请按 1 → 2 → 3 顺序操作</span></div>"
    )


def _step_heading(number: int, title: str, description: str) -> str:
    return (
        f'<div class="step-heading"><span class="step-number">{number}</span>'
        f"<span>{escape(title)}</span></div>"
        f'<p class="step-copy">{escape(description)}</p>'
    )


def _select_main_site(site_name: str):
    tab_id = MAIN_SITE_TABS.get(site_name, "court")
    return gr.Tabs(selected=tab_id), gr.Dropdown(value="__more__")


def _select_more_tool(tool_name: str | None):
    if tool_name not in MORE_TOOL_TABS:
        return gr.Tabs(selected="court"), gr.Radio(value="裁判文书网")
    return gr.Tabs(selected=MORE_TOOL_TABS[tool_name]), gr.Radio(value=None)


def _refresh_company_dashboard(company_text):
    """A changed company list starts a fresh, zero-result dashboard."""

    snapshot = snapshot_from_status(company_text)
    return (
        render_company_counter(company_text),
        snapshot.to_state(),
        render_metric_cards(snapshot),
        render_task_state(snapshot),
        render_progress(snapshot),
    )


def _begin_ui_task(company_text: str, site_name: str):
    snapshot = snapshot_from_status(company_text, phase="running")
    timestamp = datetime.now().strftime("%H:%M:%S")
    log_text = f"[{timestamp}] {site_name}\n任务已提交，正在执行检索。"
    return (
        gr.Button(interactive=False),
        snapshot.to_state(),
        render_metric_cards(snapshot),
        render_task_state(snapshot, site_name),
        log_text,
        render_progress(snapshot),
    )


def _finish_ui_task(company_text: str, status_text: str, site_name: str):
    status = str(status_text or "")
    snapshot = snapshot_from_status(company_text, status, phase="finished")
    timestamp = datetime.now().strftime("%H:%M:%S")
    log_text = f"[{timestamp}] {site_name}\n{status or '任务未返回状态文本。'}"
    return (
        gr.Button(interactive=True),
        snapshot.to_state(),
        render_metric_cards(snapshot),
        render_task_state(snapshot, site_name),
        log_text,
        render_progress(snapshot),
    )


def _wire_search_event(
    *,
    button,
    callback,
    callback_outputs,
    status_output,
    site_name,
    company_input,
    dashboard_state,
    dashboard_metrics,
    task_state_html,
    activity_log,
    progress_html,
):
    """Add UI lifecycle updates around an unchanged search callback."""

    started = button.click(
        fn=lambda company_text: _begin_ui_task(company_text, site_name),
        inputs=company_input,
        outputs=[
            button,
            dashboard_state,
            dashboard_metrics,
            task_state_html,
            activity_log,
            progress_html,
        ],
        queue=False,
        show_progress="hidden",
    )
    finished = started.then(
        fn=callback,
        inputs=company_input,
        outputs=callback_outputs,
        show_progress="minimal",
        trigger_mode="once",
        concurrency_limit=1,
        concurrency_id=f"octo-search-{site_name}",
    )
    finished.then(
        fn=lambda company_text, status_text: _finish_ui_task(
            company_text,
            status_text,
            site_name,
        ),
        inputs=[company_input, status_output],
        outputs=[
            button,
            dashboard_state,
            dashboard_metrics,
            task_state_html,
            activity_log,
            progress_html,
        ],
        queue=False,
        show_progress="hidden",
    )



# =========================
# Gradio 页面
# =========================

initial_snapshot = DashboardSnapshot()

with gr.Blocks(
    title="Octo Webcheck｜企业合规风险智能核查平台",
    fill_width=True,
) as demo:
    dashboard_state = gr.State(initial_snapshot.to_state())

    with gr.Row(elem_id="octo-app-shell"):
        with gr.Column(scale=0, min_width=252, elem_id="octo-sidebar"):
            gr.HTML(_sidebar_html() + _sidebar_bottom_html())

        with gr.Column(scale=1, min_width=0, elem_id="octo-workbench"):
            gr.HTML(
                """
                <header class="workbench-heading">
                  <div>
                    <span class="workbench-eyebrow">Legal &amp; Compliance Operations</span>
                    <h1>企业核查工作台</h1>
                    <p>统一管理企业名单、官方站点检索与证据文件。</p>
                  </div>
                </header>
                """
            )

            dashboard_metrics = gr.HTML(
                render_metric_cards(initial_snapshot),
                elem_id="dashboard-metrics",
            )

            with gr.Group(elem_id="company-card"):
                gr.HTML(
                    _section_heading(
                        "公司名称",
                        "请输入公司名称，多个公司请用逗号或换行分隔。",
                    )
                )
                company_input = gr.Textbox(
                    label="公司名称",
                    show_label=False,
                    placeholder=(
                        "请输入公司名称，多个公司请用逗号或换行分隔，"
                        "例如：阿里巴巴集团，抖音集团"
                    ),
                    lines=3,
                    max_lines=8,
                    interactive=True,
                    container=False,
                    elem_id="company-input",
                )
                with gr.Row(elem_classes=["company-card-footer"]):
                    company_counter = gr.HTML(
                        render_company_counter(""),
                        elem_id="company-counter",
                    )
                    clear_company_btn = gr.Button(
                        "清空公司名称",
                        variant="secondary",
                        scale=0,
                        min_width=116,
                        elem_id="clear-company-btn",
                        elem_classes=["secondary-action"],
                    )

            with gr.Group(elem_id="site-selector-card"):
                gr.HTML(
                    _section_heading(
                        "选择核查站点",
                        "当前站点将高亮显示；更多工具包含两个信用中国事项。",
                    )
                )
                with gr.Row(elem_classes=["site-selector-row"]):
                    main_site_selector = gr.Radio(
                        choices=list(MAIN_SITE_TABS),
                        value="裁判文书网",
                        label="主站点",
                        show_label=False,
                        container=False,
                        elem_id="main-site-selector",
                    )
                    more_tools_dropdown = gr.Dropdown(
                        choices=MORE_TOOL_CHOICES,
                        value="__more__",
                        label="更多工具",
                        show_label=False,
                        container=False,
                        filterable=False,
                        scale=0,
                        min_width=235,
                        elem_id="more-tools-dropdown",
                    )

            with gr.Tabs(selected="court", elem_id="site-content-tabs") as site_tabs:
                with gr.Tab(
                    "裁判文书网",
                    id="court",
                    elem_id="site-court",
                    elem_classes=["site-panel"],
                ):
                    with gr.Group(elem_classes=["site-workflow-card"]):
                        gr.HTML(_workflow_heading("裁判文书网"))
                        with gr.Row(elem_classes=["workflow-row"]):
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-login"]):
                                gr.HTML(
                                    _step_heading(
                                        1,
                                        "登录裁判文书网",
                                        "打开持久化浏览器并完成登录，登录后不要关闭页面。",
                                    )
                                )
                                open_login_btn = gr.Button(
                                    "打开裁判文书网登录页面",
                                    variant="primary",
                                    elem_classes=["primary-action"],
                                )
                                confirm_login_btn = gr.Button(
                                    "我已登录",
                                    variant="secondary",
                                    elem_classes=["secondary-action"],
                                )
                                login_status = gr.Textbox(
                                    label="登录状态",
                                    lines=2,
                                    max_lines=5,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-search"]):
                                gr.HTML(
                                    _step_heading(
                                        2,
                                        "开始检索",
                                        "按输入顺序检索企业，将查询页面另存为 PDF，包含保存时间和网址。",
                                    )
                                )
                                court_search_btn = gr.Button(
                                    "开始检索裁判文书网",
                                    variant="primary",
                                    elem_classes=["search-action"],
                                )
                                court_status = gr.Textbox(
                                    label="裁判文书网运行状态",
                                    lines=4,
                                    max_lines=10,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-download"]):
                                gr.HTML(
                                    _step_heading(
                                        3,
                                        "下载结果",
                                        "任务完成后，证据 ZIP 与批量检索记录将在此出现。",
                                    )
                                )
                                court_zip_file = gr.File(
                                    label="裁判文书网页面 PDF ZIP",
                                    elem_classes=["result-file"],
                                )
                                court_excel_file = gr.File(
                                    label="裁判文书网批量检索记录 Excel",
                                    elem_classes=["result-file"],
                                )
                        with gr.Accordion(
                            "查看操作与证据说明",
                            open=False,
                            elem_classes=["site-details"],
                        ):
                            gr.Markdown(
                                "每家公司将查询页面按原网页宽高另存为一个完整 PDF，保留页面布局。"
                                "PDF 每页页眉包含保存时间（含时区）和完整网址，"
                                "便于核对查询页面来源。"
                            )

                with gr.Tab(
                    "执行信息公开网",
                    id="execution",
                    elem_id="site-execution",
                    elem_classes=["site-panel"],
                ):
                    with gr.Group(elem_classes=["site-workflow-card"]):
                        gr.HTML(_workflow_heading("执行信息公开网"))
                        with gr.Row(elem_classes=["workflow-row"]):
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-login"]):
                                gr.HTML(
                                    _step_heading(
                                        1,
                                        "打开目标网站",
                                        "使用系统 Google Chrome 打开执行信息公开网。",
                                    )
                                )
                                open_zx_btn = gr.Button(
                                    "打开执行信息公开网",
                                    variant="primary",
                                    elem_classes=["primary-action"],
                                )
                                zx_status = gr.Textbox(
                                    label="执行信息公开网状态",
                                    lines=3,
                                    max_lines=7,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-search"]):
                                gr.HTML(
                                    _step_heading(
                                        2,
                                        "开始检索",
                                        "程序填入企业名称；组织机构代码与验证码由人工补充并提交。",
                                    )
                                )
                                zx_batch_btn = gr.Button(
                                    "开始执行网半自动批量检索",
                                    variant="primary",
                                    elem_classes=["search-action"],
                                )
                                zx_capture_btn = gr.Button(
                                    "我已完成查询，截图留痕",
                                    variant="secondary",
                                    elem_classes=["secondary-action"],
                                )
                                zx_run_status = gr.Textbox(
                                    label="执行信息公开网运行状态",
                                    lines=4,
                                    max_lines=10,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-download"]):
                                gr.HTML(
                                    _step_heading(
                                        3,
                                        "下载结果",
                                        "截图 ZIP 与检索记录 Excel 仅在生成后可下载。",
                                    )
                                )
                                zx_zip_file = gr.File(
                                    label="执行信息公开网截图 ZIP",
                                    elem_classes=["result-file"],
                                )
                                zx_excel_file = gr.File(
                                    label="执行信息公开网截图记录 Excel",
                                    elem_classes=["result-file"],
                                )
                        with gr.Accordion(
                            "查看半自动检索说明",
                            open=False,
                            elem_classes=["site-details"],
                        ):
                            gr.Markdown(
                                """
                                1. 点击“打开执行信息公开网”，再开始半自动批量检索；
                                2. Octo 自动填写当前公司名称并刷新验证码；
                                3. 你在网页中补充组织机构代码/统一社会信用代码，按原样输入验证码并点击红色“查询”；
                                4. 验证失败时程序留在当前公司等待重试；查询成功后等待 3 秒并原样截取当前电脑屏幕，不调整浏览器窗口大小、位置、页面缩放或鼠标位置；
                                5. 单次人工查询可使用“我已完成查询，截图留痕”。

                                首次屏幕截图需在“系统设置 → 隐私与安全性 → 屏幕与系统音频录制”中授权运行 Octo 的应用。
                                """
                            )

                with gr.Tab(
                    "国家网信办",
                    id="cac",
                    elem_id="site-cac",
                    elem_classes=["site-panel"],
                ):
                    with gr.Group(elem_classes=["site-workflow-card"]):
                        gr.HTML(_workflow_heading("国家网信办"))
                        with gr.Row(elem_classes=["workflow-row"]):
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-login"]):
                                gr.HTML(
                                    _step_heading(
                                        1,
                                        "打开目标网站",
                                        "打开国家互联网信息办公室官网，无需单独登录确认。",
                                    )
                                )
                                open_cac_btn = gr.Button(
                                    "打开国家网信办",
                                    variant="primary",
                                    elem_classes=["primary-action"],
                                )
                                cac_status = gr.Textbox(
                                    label="国家网信办状态",
                                    lines=2,
                                    max_lines=5,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-search"]):
                                gr.HTML(
                                    _step_heading(
                                        2,
                                        "开始检索",
                                        "按公司名称批量检索并等待结果页稳定。",
                                    )
                                )
                                cac_search_btn = gr.Button(
                                    "开始检索国家网信办",
                                    variant="primary",
                                    elem_classes=["search-action"],
                                )
                                cac_run_status = gr.Textbox(
                                    label="国家网信办运行状态",
                                    lines=4,
                                    max_lines=10,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-download"]):
                                gr.HTML(
                                    _step_heading(
                                        3,
                                        "下载结果",
                                        "截图 ZIP 与检索记录 Excel 仅在生成后可下载。",
                                    )
                                )
                                cac_zip_file = gr.File(
                                    label="国家网信办截图 ZIP",
                                    elem_classes=["result-file"],
                                )
                                cac_excel_file = gr.File(
                                    label="国家网信办检索记录 Excel",
                                    elem_classes=["result-file"],
                                )
                        with gr.Accordion(
                            "查看截图说明",
                            open=False,
                            elem_classes=["site-details"],
                        ):
                            gr.Markdown(
                                "结果稳定后自动把鼠标移到屏幕最上方，等待 macOS "
                                "菜单栏展开，再保存包含浏览器外框和右上角系统时间的整屏截图。"
                            )

                with gr.Tab(
                    "工信部",
                    id="miit",
                    elem_id="site-miit",
                    elem_classes=["site-panel"],
                ):
                    with gr.Group(elem_classes=["site-workflow-card"]):
                        gr.HTML(_workflow_heading("工信部"))
                        with gr.Row(elem_classes=["workflow-row"]):
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-login"]):
                                gr.HTML(
                                    _step_heading(
                                        1,
                                        "打开统一检索平台",
                                        "打开工业和信息化部检索页面，无需单独登录确认。",
                                    )
                                )
                                open_miit_btn = gr.Button(
                                    "打开工信部",
                                    variant="primary",
                                    elem_classes=["primary-action"],
                                )
                                miit_status = gr.Textbox(
                                    label="工信部状态",
                                    lines=2,
                                    max_lines=5,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-search"]):
                                gr.HTML(
                                    _step_heading(
                                        2,
                                        "开始高级检索",
                                        "仅填写“包含以下完整关键词”，待企业结果稳定后截图。",
                                    )
                                )
                                miit_search_btn = gr.Button(
                                    "开始高级检索工信部",
                                    variant="primary",
                                    elem_classes=["search-action"],
                                )
                                miit_run_status = gr.Textbox(
                                    label="工信部运行状态",
                                    lines=4,
                                    max_lines=10,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-download"]):
                                gr.HTML(
                                    _step_heading(
                                        3,
                                        "下载结果",
                                        "截图 ZIP 与检索记录 Excel 仅在生成后可下载。",
                                    )
                                )
                                miit_zip_file = gr.File(
                                    label="工信部截图 ZIP",
                                    elem_classes=["result-file"],
                                )
                                miit_excel_file = gr.File(
                                    label="工信部检索记录 Excel",
                                    elem_classes=["result-file"],
                                )
                        with gr.Accordion(
                            "查看检索稳定性说明",
                            open=False,
                            elem_classes=["site-details"],
                        ):
                            gr.Markdown(
                                "首家公司会先等待官网默认结果加载；企业结果连续稳定并额外"
                                "等待 2 秒后，程序会在最后一刻关闭联想词并确认没有重新弹出。"
                                "随后将鼠标移到屏幕最上方，等待菜单栏和右上角时间展开后截图。"
                            )

                with gr.Tab(
                    "中国证监会网站",
                    id="csrc",
                    elem_id="site-csrc",
                    elem_classes=["site-panel"],
                ):
                    with gr.Group(elem_classes=["site-workflow-card"]):
                        gr.HTML(_workflow_heading("中国证监会网站"))
                        with gr.Row(elem_classes=["workflow-row"]):
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-login"]):
                                gr.HTML(
                                    _step_heading(
                                        1,
                                        "打开证监会网站",
                                        "启动独立系统 Chrome 并进入中国证监会官网。",
                                    )
                                )
                                csrc_open_btn = gr.Button(
                                    "打开中国证监会网站",
                                    variant="primary",
                                    elem_classes=["primary-action"],
                                )
                                csrc_open_status = gr.Textbox(
                                    label="中国证监会网站状态",
                                    lines=3,
                                    max_lines=7,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-search"]):
                                gr.HTML(
                                    _step_heading(
                                        2,
                                        "开始全文检索",
                                        "自动使用右上角检索框，并兼容结果在当前页或新标签页打开。",
                                    )
                                )
                                csrc_search_btn = gr.Button(
                                    "开始批量检索中国证监会网站",
                                    variant="primary",
                                    elem_classes=["search-action"],
                                )
                                csrc_run_status = gr.Textbox(
                                    label="中国证监会网站运行状态",
                                    lines=4,
                                    max_lines=10,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-download"]):
                                gr.HTML(
                                    _step_heading(
                                        3,
                                        "下载结果",
                                        "证据 ZIP、检索台账和结构化 JSON 仅在生成后出现。",
                                    )
                                )
                                csrc_zip_file = gr.File(
                                    label="中国证监会网站证据 ZIP",
                                    elem_classes=["result-file"],
                                )
                                csrc_excel_file = gr.File(
                                    label="中国证监会网站检索台账 Excel",
                                    elem_classes=["result-file"],
                                )
                                csrc_json_file = gr.File(
                                    label="中国证监会网站检索结果 JSON",
                                    elem_classes=["result-file"],
                                )
                        with gr.Accordion(
                            "查看结果与截图说明",
                            open=False,
                            elem_classes=["site-details"],
                        ):
                            gr.Markdown(
                                "程序会等待“相关结果 N 个”与当前企业名称稳定回显。"
                                "每家公司保存网页完整长截图和电脑时间现场截图；现场截图前"
                                "最大化 Chrome、把鼠标移到屏幕顶部并等待菜单栏展开。"
                            )

                with gr.Tab(
                    "证监会失信记录查询",
                    id="csrc-dishonest",
                    elem_id="site-csrc-dishonest",
                    elem_classes=["site-panel"],
                ):
                    with gr.Group(elem_classes=["site-workflow-card"]):
                        gr.HTML(_workflow_heading("证监会失信记录查询"))
                        with gr.Row(elem_classes=["workflow-row"]):
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-login"]):
                                gr.HTML(
                                    _step_heading(
                                        1,
                                        "打开失信查询平台",
                                        "启动独立系统 Chrome 并进入官方失信记录查询平台。",
                                    )
                                )
                                csrc_dishonest_open_btn = gr.Button(
                                    "打开证监会失信查询平台",
                                    variant="primary",
                                    elem_classes=["primary-action"],
                                )
                                csrc_dishonest_open_status = gr.Textbox(
                                    label="证监会失信查询平台状态",
                                    lines=3,
                                    max_lines=7,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-search"]):
                                gr.HTML(
                                    _step_heading(
                                        2,
                                        "开始记录查询",
                                        "只填写企业名称；验证码由人工完成，进入结果页后自动续跑。",
                                    )
                                )
                                csrc_dishonest_search_btn = gr.Button(
                                    "开始批量查询证监会失信记录",
                                    variant="primary",
                                    elem_classes=["search-action"],
                                )
                                csrc_dishonest_run_status = gr.Textbox(
                                    label="证监会失信记录运行状态",
                                    lines=4,
                                    max_lines=10,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-download"]):
                                gr.HTML(
                                    _step_heading(
                                        3,
                                        "下载结果",
                                        "证据 ZIP、查询台账和结构化 JSON 仅在生成后出现。",
                                    )
                                )
                                csrc_dishonest_zip_file = gr.File(
                                    label="证监会失信记录证据 ZIP",
                                    elem_classes=["result-file"],
                                )
                                csrc_dishonest_excel_file = gr.File(
                                    label="证监会失信记录查询台账 Excel",
                                    elem_classes=["result-file"],
                                )
                                csrc_dishonest_json_file = gr.File(
                                    label="证监会失信记录查询结果 JSON",
                                    elem_classes=["result-file"],
                                )
                        with gr.Accordion(
                            "查看验证码与判定说明",
                            open=False,
                            elem_classes=["site-details"],
                        ):
                            gr.Markdown(
                                "只填写第一项“违法违规失信者姓名/名称”，不填写身份证号码"
                                "或统一社会信用代码。验证码由你在 Chrome 中人工完成，程序"
                                "等待最多 5 分钟并在当前企业结果页出现后自动继续。只有官网"
                                "明确显示“无符合条件记录”才记为 NO_HIT；结果表出现完整企业"
                                "名称才记为 HIT，相似名称进入人工复核。每家公司同时保存网页"
                                "长截图和包含 macOS 系统时间的电脑现场截图。"
                            )

                with gr.Tab(
                    "国家企业信用信息公示系统（行政处罚）",
                    id="gsxt",
                    elem_id="site-gsxt",
                    elem_classes=["site-panel"],
                ):
                    with gr.Group(elem_classes=["site-workflow-card"]):
                        gr.HTML(_workflow_heading("国家企业信用信息公示系统（行政处罚）"))
                        with gr.Row(elem_classes=["workflow-row"]):
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-login"]):
                                gr.HTML(
                                    _step_heading(
                                        1,
                                        "启动、接管并确认登录",
                                        "使用专用 Edge；人工进入查询首页后依次接管并确认。",
                                    )
                                )
                                gsxt_open_btn = gr.Button(
                                    "启动 GSXT 专用 Edge",
                                    variant="primary",
                                    elem_classes=["primary-action"],
                                )
                                gsxt_recover_btn = gr.Button(
                                    "接管当前 GSXT 页面",
                                    variant="secondary",
                                    elem_classes=["secondary-action"],
                                )
                                gsxt_confirm_btn = gr.Button(
                                    "我已登录，继续查询",
                                    variant="secondary",
                                    elem_classes=["secondary-action"],
                                )
                                gsxt_login_status = gr.Textbox(
                                    label="页面与登录人工检查点",
                                    lines=3,
                                    max_lines=8,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                                gsxt_diagnostic_file = gr.File(
                                    label="GSXT 首页加载诊断 ZIP",
                                    elem_classes=["result-file"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-search"]):
                                gr.HTML(
                                    _step_heading(
                                        2,
                                        "开始行政处罚查询",
                                        "验证码由人工完成；程序检测结果页稳定后自动继续。",
                                    )
                                )
                                gsxt_search_btn = gr.Button(
                                    "开始批量查询行政处罚信息",
                                    variant="primary",
                                    elem_classes=["search-action"],
                                )
                                gsxt_resume_btn = gr.Button(
                                    "继续",
                                    variant="secondary",
                                    elem_classes=["secondary-action"],
                                )
                                gr.Markdown(
                                    "中断后恢复 Edge 查询首页，再点「继续」。已完成的企业不会重跑；"
                                    "继续使用原清单、编号和输出目录。每家自动保存进度，重启后仍可继续最近一批。"
                                )
                                gsxt_run_status = gr.Textbox(
                                    label="GSXT 运行状态",
                                    lines=4,
                                    max_lines=10,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-download"]):
                                gr.HTML(
                                    _step_heading(
                                        3,
                                        "下载结果",
                                        "行政处罚证据、台账与结果 JSON 仅在生成后出现。",
                                    )
                                )
                                gsxt_zip_file = gr.File(
                                    label="GSXT 行政处罚证据 ZIP",
                                    elem_classes=["result-file"],
                                )
                                gsxt_excel_file = gr.File(
                                    label="GSXT 行政处罚台账 Excel",
                                    elem_classes=["result-file"],
                                )
                                gsxt_json_file = gr.File(
                                    label="GSXT 行政处罚结果 JSON",
                                    elem_classes=["result-file"],
                                )
                        with gr.Accordion(
                            "查看登录、验证码与证据说明",
                            open=False,
                            elem_classes=["site-details"],
                        ):
                            gr.Markdown(
                                "Octo 只启动可接管的独立持久化 Edge，不自动打开 GSXT。"
                                "请在该 Edge 中手动进入网站、完成登录或验证，并停留在显示企业"
                                "搜索框的首页，再点击“接管当前 GSXT 页面”和“我已登录”。"
                                "程序不保存账号密码、不绕过验证；主体名称或信用代码无法唯一"
                                "核对时不会猜选。企业查询出现验证码时暂停最多 5 分钟，你在"
                                "Edge 中完成后程序自动续跑。进入企业详情后，程序依次打开行政处罚"
                                "信息、列入经营异常名录信息和列入严重违法失信名单（黑名单）信息；"
                                "成功判定后每家只保存一张带查询信息抬头的网页整页截图；处罚记录"
                                "有多页时，逐页各保存一张整页截图。"
                                "每查完一家随机停 5～10 秒再查下一家；官网拒绝查询（结果页空白、"
                                "HTTP 400）时会立即识别，冷却约 2 分钟后自动重试这一家一次，"
                                "仍被拒才暂停批次。"
                            )

                with gr.Tab(
                    "信用中国（严重失信主体名单查询）",
                    id="credit-serious",
                    elem_id="site-credit-serious",
                    elem_classes=["site-panel"],
                ):
                    with gr.Group(elem_classes=["site-workflow-card"]):
                        gr.HTML(_workflow_heading("信用中国（严重失信主体名单查询）"))
                        with gr.Row(elem_classes=["workflow-row"]):
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-login"]):
                                gr.HTML(
                                    _step_heading(
                                        1,
                                        "打开目标名单",
                                        "使用信用中国专用 Google Chrome 进入严重失信主体名单页面。",
                                    )
                                )
                                serious_open_btn = gr.Button(
                                    "打开信用中国（严重失信主体名单）",
                                    variant="primary",
                                    elem_classes=["primary-action"],
                                )
                                serious_open_status = gr.Textbox(
                                    label="打开状态",
                                    lines=3,
                                    max_lines=7,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-search"]):
                                gr.HTML(
                                    _step_heading(
                                        2,
                                        "开始名单检索",
                                        "在 Chrome 中完成人工验证码后，程序自动检测结果并续跑。",
                                    )
                                )
                                serious_search_btn = gr.Button(
                                    "开始严重失信主体名单检索",
                                    variant="primary",
                                    elem_classes=["search-action"],
                                )
                                serious_manual_btn = gr.Button(
                                    "备用：手动确认验证码已完成",
                                    variant="secondary",
                                    elem_classes=["secondary-action"],
                                )
                                serious_skip_btn = gr.Button(
                                    "验证码无法处理，跳过当前企业",
                                    variant="secondary",
                                    elem_classes=["danger-quiet"],
                                )
                                serious_manual_status = gr.Textbox(
                                    label="验证码备用控制",
                                    lines=2,
                                    max_lines=5,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                                serious_run_status = gr.Textbox(
                                    label="严重失信主体名单运行状态",
                                    lines=4,
                                    max_lines=10,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-download"]):
                                gr.HTML(
                                    _step_heading(
                                        3,
                                        "下载结果",
                                        "证据 ZIP 与记录 Excel 仅在生成后可下载。",
                                    )
                                )
                                serious_zip_file = gr.File(
                                    label="严重失信主体名单证据 ZIP",
                                    elem_classes=["result-file"],
                                )
                                serious_excel_file = gr.File(
                                    label="严重失信主体名单记录 Excel",
                                    elem_classes=["result-file"],
                                )
                        with gr.Accordion(
                            "查看验证码与截图说明",
                            open=False,
                            elem_classes=["site-details"],
                        ):
                            gr.Markdown(
                                "本页只执行 `serious_dishonest_entities`。无验证码时自动完成；"
                                "出现验证码时暂停最多 5 分钟。请直接在 Chrome 中人工完成验证；"
                                "程序检测到弹窗消失且当前企业结果稳定后会自动续跑，无需返回"
                                "本页确认。只有自动等待异常时才使用备用确认；无法处理时可点击"
                                "跳过。最终截图前会把鼠标移到屏幕最上方，等待菜单栏与系统时间"
                                "展开。"
                            )

                with gr.Tab(
                    "信用中国（政府采购严重违法失信行为记录名单）",
                    id="credit-procurement",
                    elem_id="site-credit-procurement",
                    elem_classes=["site-panel"],
                ):
                    with gr.Group(elem_classes=["site-workflow-card"]):
                        gr.HTML(_workflow_heading("信用中国（政府采购严重违法失信行为记录名单）"))
                        with gr.Row(elem_classes=["workflow-row"]):
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-login"]):
                                gr.HTML(
                                    _step_heading(
                                        1,
                                        "打开目标名单",
                                        "使用信用中国专用 Google Chrome 进入政府采购严重违法失信名单。",
                                    )
                                )
                                procurement_open_btn = gr.Button(
                                    "打开信用中国（政府采购名单）",
                                    variant="primary",
                                    elem_classes=["primary-action"],
                                )
                                procurement_open_status = gr.Textbox(
                                    label="打开状态",
                                    lines=3,
                                    max_lines=7,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                                procurement_diagnostic_file = gr.File(
                                    label="页面结构诊断（仅打开失败时生成）",
                                    elem_classes=["result-file"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-search"]):
                                gr.HTML(
                                    _step_heading(
                                        2,
                                        "开始名单检索",
                                        "在 Chrome 中完成人工验证码后，程序自动检测结果并续跑。",
                                    )
                                )
                                procurement_search_btn = gr.Button(
                                    "开始政府采购名单检索",
                                    variant="primary",
                                    elem_classes=["search-action"],
                                )
                                procurement_manual_btn = gr.Button(
                                    "备用：手动确认验证码已完成",
                                    variant="secondary",
                                    elem_classes=["secondary-action"],
                                )
                                procurement_skip_btn = gr.Button(
                                    "验证码无法处理，跳过当前企业",
                                    variant="secondary",
                                    elem_classes=["danger-quiet"],
                                )
                                procurement_manual_status = gr.Textbox(
                                    label="验证码备用控制",
                                    lines=2,
                                    max_lines=5,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                                procurement_run_status = gr.Textbox(
                                    label="政府采购名单运行状态",
                                    lines=4,
                                    max_lines=10,
                                    interactive=False,
                                    elem_classes=["compact-status"],
                                )
                            with gr.Column(scale=1, elem_classes=["workflow-step", "step-download"]):
                                gr.HTML(
                                    _step_heading(
                                        3,
                                        "下载结果",
                                        "证据 ZIP 与记录 Excel 仅在生成后可下载。",
                                    )
                                )
                                procurement_zip_file = gr.File(
                                    label="政府采购名单证据 ZIP",
                                    elem_classes=["result-file"],
                                )
                                procurement_excel_file = gr.File(
                                    label="政府采购名单记录 Excel",
                                    elem_classes=["result-file"],
                                )
                        with gr.Accordion(
                            "查看验证码与截图说明",
                            open=False,
                            elem_classes=["site-details"],
                        ):
                            gr.Markdown(
                                "本页只执行 `government_procurement_blacklist`。无验证码时自动"
                                "完成；出现验证码时暂停最多 5 分钟。请直接在 Chrome 中人工"
                                "完成验证；程序检测到弹窗消失且当前企业结果稳定后会自动续跑，"
                                "无需返回本页确认。只有自动等待异常时才使用备用确认；无法处理"
                                "时可点击跳过。最终截图前会把鼠标移到屏幕最上方，等待菜单栏与"
                                "系统时间展开。"
                            )

            with gr.Group(elem_id="monitor-card"):
                with gr.Row(elem_classes=["monitor-row"]):
                    with gr.Column(scale=1, elem_classes=["monitor-panel"]):
                        gr.HTML('<div class="monitor-title">任务状态</div>')
                        task_state_html = gr.HTML(
                            render_task_state(initial_snapshot),
                            elem_id="task-state-output",
                        )
                    with gr.Column(scale=1, elem_classes=["monitor-panel"]):
                        gr.HTML('<div class="monitor-title">运行日志</div>')
                        activity_log = gr.Textbox(
                            value="暂无运行日志。\n任务执行信息与关键错误将完整显示在这里。",
                            label="运行日志",
                            show_label=False,
                            lines=6,
                            max_lines=12,
                            interactive=False,
                            container=False,
                            elem_id="activity-log",
                        )
                    with gr.Column(scale=1, elem_classes=["monitor-panel"]):
                        gr.HTML('<div class="monitor-title">检索进度</div>')
                        progress_html = gr.HTML(
                            render_progress(initial_snapshot),
                            elem_id="progress-output",
                        )

            with gr.Group(elem_id="global-tip"):
                gr.HTML(
                    """
                    <div class="global-tip-content">
                      <span class="global-tip-icon" aria-hidden="true">i</span>
                      <span><strong>提示：</strong>为确保检索证据准确，请先完成目标网站所需的登录或人工验证。需要系统时间证据的站点会在截图前自动将鼠标移至屏幕顶部；请确认 macOS 已向实际运行 Octo 的 Terminal、iTerm、PyCharm 或 VS Code 授予“屏幕与系统音频录制”权限，并在截图等待期间不要移动鼠标。</span>
                    </div>
                    """
                )

    # 站点导航只切换 Gradio 原生 Tab，不触碰任何站点运行状态。
    main_site_selector.input(
        fn=_select_main_site,
        inputs=main_site_selector,
        outputs=[site_tabs, more_tools_dropdown],
        queue=False,
        show_progress="hidden",
    )
    more_tools_dropdown.input(
        fn=_select_more_tool,
        inputs=more_tools_dropdown,
        outputs=[site_tabs, main_site_selector],
        queue=False,
        show_progress="hidden",
    )

    clear_company_btn.click(
        fn=lambda: "",
        inputs=[],
        outputs=company_input,
        queue=False,
        show_progress="hidden",
    )
    company_input.change(
        fn=_refresh_company_dashboard,
        inputs=company_input,
        outputs=[
            company_counter,
            dashboard_state,
            dashboard_metrics,
            task_state_html,
            progress_html,
        ],
        queue=False,
        show_progress="hidden",
    )

    # 登录、打开页面与验证码备用控制事件。
    open_login_btn.click(open_login_browser, [], login_status)
    confirm_login_btn.click(confirm_login, [], login_status)
    open_zx_btn.click(open_zx_browser, [], zx_status)
    open_cac_btn.click(open_cac_browser, [], cac_status)
    open_miit_btn.click(open_miit_browser, [], miit_status)
    csrc_open_btn.click(open_csrc_browser, [], csrc_open_status)
    csrc_dishonest_open_btn.click(
        open_csrc_dishonest_browser,
        [],
        csrc_dishonest_open_status,
    )
    gsxt_open_btn.click(
        open_gsxt_browser,
        [],
        [gsxt_login_status, gsxt_diagnostic_file],
    )
    gsxt_recover_btn.click(
        attach_gsxt_user_page,
        [],
        [gsxt_login_status, gsxt_diagnostic_file],
    )
    gsxt_confirm_btn.click(confirm_gsxt_login, [], gsxt_login_status)
    serious_open_btn.click(
        open_credit_china_serious_browser,
        [],
        serious_open_status,
    )
    serious_manual_btn.click(
        confirm_credit_china_manual_captcha,
        [],
        serious_manual_status,
        queue=False,
    )
    serious_skip_btn.click(
        skip_credit_china_manual_captcha,
        [],
        serious_manual_status,
        queue=False,
    )
    procurement_open_btn.click(
        open_credit_china_procurement_browser,
        [],
        [procurement_open_status, procurement_diagnostic_file],
    )
    procurement_manual_btn.click(
        confirm_credit_china_manual_captcha,
        [],
        procurement_manual_status,
        queue=False,
    )
    procurement_skip_btn.click(
        skip_credit_china_manual_captcha,
        [],
        procurement_manual_status,
        queue=False,
    )

    common_dashboard_components = {
        "company_input": company_input,
        "dashboard_state": dashboard_state,
        "dashboard_metrics": dashboard_metrics,
        "task_state_html": task_state_html,
        "activity_log": activity_log,
        "progress_html": progress_html,
    }

    # 检索事件：业务回调与原输出组件不变，仅在前后刷新 UI 状态。
    _wire_search_event(
        button=court_search_btn,
        callback=search_court_company,
        callback_outputs=[court_zip_file, court_excel_file, court_status],
        status_output=court_status,
        site_name="裁判文书网",
        **common_dashboard_components,
    )
    _wire_search_event(
        button=zx_batch_btn,
        callback=run_zx_human_batch,
        callback_outputs=[zx_zip_file, zx_excel_file, zx_run_status],
        status_output=zx_run_status,
        site_name="执行信息公开网",
        **common_dashboard_components,
    )
    _wire_search_event(
        button=zx_capture_btn,
        callback=capture_zx_page,
        callback_outputs=[zx_zip_file, zx_excel_file, zx_run_status],
        status_output=zx_run_status,
        site_name="执行信息公开网（人工截图）",
        **common_dashboard_components,
    )
    _wire_search_event(
        button=cac_search_btn,
        callback=search_cac_keywords,
        callback_outputs=[cac_zip_file, cac_excel_file, cac_run_status],
        status_output=cac_run_status,
        site_name="国家网信办",
        **common_dashboard_components,
    )
    _wire_search_event(
        button=miit_search_btn,
        callback=search_miit_company,
        callback_outputs=[miit_zip_file, miit_excel_file, miit_run_status],
        status_output=miit_run_status,
        site_name="工信部",
        **common_dashboard_components,
    )
    _wire_search_event(
        button=csrc_search_btn,
        callback=search_csrc_companies,
        callback_outputs=[
            csrc_zip_file,
            csrc_excel_file,
            csrc_json_file,
            csrc_run_status,
        ],
        status_output=csrc_run_status,
        site_name="中国证监会网站",
        **common_dashboard_components,
    )
    _wire_search_event(
        button=csrc_dishonest_search_btn,
        callback=search_csrc_dishonest_companies,
        callback_outputs=[
            csrc_dishonest_zip_file,
            csrc_dishonest_excel_file,
            csrc_dishonest_json_file,
            csrc_dishonest_run_status,
        ],
        status_output=csrc_dishonest_run_status,
        site_name="证监会失信记录查询",
        **common_dashboard_components,
    )
    # GSXT 两个按钮共享运行状态，避免运行中排队启动另一批。
    def begin_gsxt(company_text, resume=False):
        if resume and not (company_text or "").strip():
            try:
                state = load_latest_gsxt_batch()
                if state is not None:
                    company_text = "\n".join(state.company_names)
            except Exception:
                pass  # 由业务回调显示断点读取错误。
        _, *dashboard = _begin_ui_task(company_text, "国家企业信用信息公示系统（行政处罚）")
        return company_text, gr.Button(interactive=False), gr.Button(interactive=False), *dashboard

    def finish_gsxt(company_text, status_text):
        _, *dashboard = _finish_ui_task(company_text, status_text, "国家企业信用信息公示系统（行政处罚）")
        return gr.Button(interactive=True), gr.Button(interactive=True), *dashboard

    gsxt_lifecycle_outputs = [
        gsxt_search_btn, gsxt_resume_btn, dashboard_state, dashboard_metrics,
        task_state_html, activity_log, progress_html,
    ]
    for button, callback, resume in (
        (gsxt_search_btn, search_gsxt_penalties, False),
        (gsxt_resume_btn, resume_gsxt_penalties, True),
    ):
        started = button.click(
            fn=(lambda text: begin_gsxt(text, True)) if resume else begin_gsxt,
            inputs=company_input,
            outputs=[company_input, *gsxt_lifecycle_outputs],
            queue=False,
            show_progress="hidden",
        )
        finished = started.then(
            fn=callback,
            inputs=company_input,
            outputs=[gsxt_zip_file, gsxt_excel_file, gsxt_json_file, gsxt_run_status],
            show_progress="full",
            trigger_mode="once",
            concurrency_limit=1,
            concurrency_id="octo-search-gsxt",
        )
        finished.then(
            fn=finish_gsxt,
            inputs=[company_input, gsxt_run_status],
            outputs=gsxt_lifecycle_outputs,
            queue=False,
            show_progress="hidden",
        )
    _wire_search_event(
        button=serious_search_btn,
        callback=search_credit_china_serious,
        callback_outputs=[
            serious_zip_file,
            serious_excel_file,
            serious_run_status,
        ],
        status_output=serious_run_status,
        site_name="信用中国（严重失信主体名单查询）",
        **common_dashboard_components,
    )
    _wire_search_event(
        button=procurement_search_btn,
        callback=search_credit_china_procurement,
        callback_outputs=[
            procurement_zip_file,
            procurement_excel_file,
            procurement_run_status,
        ],
        status_output=procurement_run_status,
        site_name="信用中国（政府采购严重违法失信行为记录名单）",
        **common_dashboard_components,
    )


if __name__ == "__main__":
    demo.launch(
        inbrowser=True,
        share=False,
        show_error=True,
        allowed_paths=[str(PROJECT_ROOT / "output")],
        css_paths=UI_CSS_PATH if UI_CSS_PATH.exists() else None,
    )
