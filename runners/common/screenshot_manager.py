from pathlib import Path
import ctypes
import subprocess
import sys
import time

from PIL import Image, ImageDraw, ImageFont, ImageGrab


def _load_evidence_font(size: int):
    """加载能够显示中文的系统字体；证据头不可静默生成乱码。"""
    candidates = [
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/Library/Fonts/Arial Unicode.ttf",
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    ]
    for candidate in candidates:
        font_path = Path(candidate)
        if not font_path.exists():
            continue
        try:
            return ImageFont.truetype(str(font_path), size=size)
        except Exception:
            continue
    raise RuntimeError(
        "未找到可用于中文证据头的系统字体，已停止生成证据图。"
    )


def _wrap_text_by_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font,
    max_width: int,
) -> list[str]:
    """按实际像素宽度换行，URL 和中文均可安全显示。"""
    normalized = str(text or "").strip()
    if not normalized:
        return [""]

    lines: list[str] = []
    current = ""
    for character in normalized:
        candidate = current + character
        box = draw.textbbox((0, 0), candidate, font=font)
        if current and box[2] - box[0] > max_width:
            lines.append(current)
            current = character
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def add_evidence_header(
    image_path: str | Path,
    *,
    query_item: str,
    company_name: str,
    query_time: str,
    source_url: str,
    output_path: str | Path | None = None,
) -> Path:
    """在网页截图上方扩展独立证据头，不覆盖任何原始网页像素。"""
    source_path = Path(image_path)
    target_path = Path(output_path) if output_path else source_path
    target_path.parent.mkdir(parents=True, exist_ok=True)

    if not source_path.exists() or source_path.stat().st_size == 0:
        raise RuntimeError(f"待添加证据头的截图不存在或为空：{source_path}")

    with Image.open(source_path) as opened_image:
        original = opened_image.convert("RGB")

    title_font = _load_evidence_font(26)
    body_font = _load_evidence_font(20)
    margin_x = 28
    margin_y = 22
    line_gap = 10
    max_text_width = max(240, original.width - margin_x * 2)

    measure_canvas = Image.new("RGB", (original.width, 10), "white")
    measure_draw = ImageDraw.Draw(measure_canvas)
    body_lines: list[str] = []
    for label, value in (
        ("企业名称", company_name),
        ("查询时间", query_time),
        ("当前页面 URL", source_url),
    ):
        body_lines.extend(
            _wrap_text_by_width(
                measure_draw,
                f"{label}：{value}",
                body_font,
                max_text_width,
            )
        )

    title_box = measure_draw.textbbox(
        (0, 0),
        f"查询事项：{query_item}",
        font=title_font,
    )
    title_height = title_box[3] - title_box[1]
    body_box = measure_draw.textbbox((0, 0), "示例Ag", font=body_font)
    body_height = body_box[3] - body_box[1]
    header_height = (
        margin_y * 2
        + title_height
        + 14
        + len(body_lines) * body_height
        + max(0, len(body_lines) - 1) * line_gap
        + 12
    )

    combined = Image.new(
        "RGB",
        (original.width, header_height + original.height),
        "white",
    )
    combined.paste(original, (0, header_height))
    draw = ImageDraw.Draw(combined)
    draw.rectangle(
        (0, 0, original.width - 1, header_height - 1),
        fill="#F7F8FA",
        outline="#AEB4BE",
        width=2,
    )
    draw.text(
        (margin_x, margin_y),
        f"查询事项：{query_item}",
        fill="#111827",
        font=title_font,
    )
    y = margin_y + title_height + 14
    for line in body_lines:
        draw.text(
            (margin_x, y),
            line,
            fill="#374151",
            font=body_font,
        )
        y += body_height + line_gap

    combined.save(target_path, format="PNG")
    return target_path


def _capture_macos_main_display(screenshot_path: Path) -> None:
    """
    使用 macOS 原生截图工具截取主显示器。

    相比 Pillow 的 ImageGrab，screencapture 会保留浏览器外框、
    macOS 菜单栏以及右上角的本机时间，更适合网核留痕。
    """
    command = [
        "/usr/sbin/screencapture",
        "-x",
        "-D",
        "1",
        str(screenshot_path),
    ]

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except Exception as exc:
        raise RuntimeError(
            "无法调用 macOS 原生整屏截图。"
            "请确认系统自带的 screencapture 可用。"
        ) from exc

    capture_failed = (
        result.returncode != 0
        or not screenshot_path.exists()
        or screenshot_path.stat().st_size == 0
    )

    if capture_failed:
        details = (
            result.stderr.strip()
            or result.stdout.strip()
            or "未生成截图文件"
        )
        raise RuntimeError(
            "macOS 整屏截图失败，当前无法把菜单栏和电脑时间截入证据图。"
            "请打开「系统设置 → 隐私与安全性 → 屏幕与系统音频录制」，"
            "允许你用来运行 Octo 的应用（Terminal、iTerm、PyCharm 或 "
            f"VS Code），完全退出并重新打开该应用后再试。系统信息：{details}"
        )


def capture_full_screen(path: str | Path) -> Path:
    """
    截取电脑屏幕，并保存到指定路径。

    macOS 使用系统原生 screencapture，确保菜单栏及本机时间入图；
    其他系统继续使用 Pillow ImageGrab。
    """
    screenshot_path = Path(path)
    screenshot_path.parent.mkdir(parents=True, exist_ok=True)

    if sys.platform == "darwin":
        _capture_macos_main_display(screenshot_path)
    else:
        image = ImageGrab.grab(all_screens=True)
        image.save(str(screenshot_path))

    return screenshot_path


def _move_macos_pointer_to_menu_bar() -> None:
    """把系统指针移动到主显示器顶部，使全屏空间的菜单栏展开。"""
    if sys.platform != "darwin":
        return

    framework_path = (
        "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
    )

    class CGPoint(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    class CGSize(ctypes.Structure):
        _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

    class CGRect(ctypes.Structure):
        _fields_ = [("origin", CGPoint), ("size", CGSize)]

    try:
        core_graphics = ctypes.cdll.LoadLibrary(framework_path)
        core_graphics.CGMainDisplayID.restype = ctypes.c_uint32
        core_graphics.CGDisplayBounds.argtypes = [ctypes.c_uint32]
        core_graphics.CGDisplayBounds.restype = CGRect
        core_graphics.CGWarpMouseCursorPosition.argtypes = [CGPoint]
        core_graphics.CGWarpMouseCursorPosition.restype = ctypes.c_int32

        display_id = core_graphics.CGMainDisplayID()
        bounds = core_graphics.CGDisplayBounds(display_id)
        if bounds.size.width <= 0:
            raise RuntimeError("无法读取主显示器边界。")

        result = core_graphics.CGWarpMouseCursorPosition(
            CGPoint(
                bounds.origin.x + bounds.size.width / 2.0,
                bounds.origin.y,
            )
        )
        if result != 0:
            raise RuntimeError(f"CoreGraphics 返回错误码 {result}。")
    except Exception as exc:
        raise RuntimeError(
            "无法把鼠标移动到屏幕顶部，不能确认 macOS 菜单栏与右上角时间"
            "已经展开。"
        ) from exc


def capture_full_screen_with_system_clock(
    path: str | Path,
    *,
    reveal_delay_seconds: float = 1.5,
) -> Path:
    """保存包含浏览器外框与系统时间的整屏现场截图。

    macOS 的全屏空间会自动隐藏菜单栏。本函数先把系统指针移动到主屏顶部，
    等待菜单栏展开，再调用原生 ``screencapture``。若指针无法移动则明确失败，
    避免把不含系统时间的图片误当成完整时间证据。
    """
    if sys.platform == "darwin":
        _move_macos_pointer_to_menu_bar()
        time.sleep(max(0.0, float(reveal_delay_seconds)))

    return capture_full_screen(path)


async def capture_page_screenshot(
    page,
    path: str | Path,
    full_page: bool = True,
) -> Path:
    """
    使用 Playwright 对网页进行截图。

    与 capture_full_screen 不同：
    - capture_full_screen：截取整个电脑屏幕；
    - capture_page_screenshot：截取网页内容。
    """
    screenshot_path = Path(path)
    screenshot_path.parent.mkdir(parents=True, exist_ok=True)

    await page.screenshot(
        path=str(screenshot_path),
        full_page=full_page,
    )

    return screenshot_path
