from datetime import datetime
from html import escape
import math
from pathlib import Path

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


COURT_URL = "https://wenshu.court.gov.cn/"
COURT_SITE_NAME = "中国裁判文书网"
COURT_OUTPUT_NAME = "裁判文书网"


async def perform_court_search(
    page,
    company_name: str,
) -> None:
    """
    在中国裁判文书网执行一次检索。

    该函数只负责网页操作，不负责：
    - 创建文件夹；
    - PDF 命名；
    - Excel；
    - ZIP；
    - 状态记录。
    """
    await page.bring_to_front()

    # 每次检索都重新回到首页，
    # 避免上一次关键词或搜索状态影响本次检索。
    await page.goto(
        COURT_URL,
        wait_until="domcontentloaded",
        timeout=60000,
    )

    await page.wait_for_timeout(3000)

    search_box = page.locator("input:visible").first

    await search_box.click()

    # 直接清空输入框，比在 Mac 上使用 Control+A 更稳定。
    await search_box.fill("")

    # 保留逐字输入效果，避免部分网站无法响应瞬间填充。
    await search_box.type(
        company_name,
        delay=50,
    )

    search_button = page.locator("text=搜索").first

    await search_button.click()

    # 暂时保留原来的等待时间。
    # 后续确认页面结构稳定后，再改成等待具体结果元素。
    await page.wait_for_timeout(8000)


async def capture_court_evidence(
    page,
    pdf_path: Path,
) -> tuple[list[str], str]:
    """将当前查询页面另存为 PDF，保留网页宽高与布局，补充保存时间和完整网址。"""
    try:
        await page.bring_to_front()
        await page.wait_for_timeout(800)
        saved_at = datetime.now().astimezone().isoformat(sep=" ", timespec="seconds")
        source_url = page.url
        # 此站通过 JS 固定左右栏宽度；A4 会改变可用宽度，导致浮动栏换行、
        # 检索条件被裁切。按屏幕布局的实际宽高导出整页，不能强制 A4。
        dimensions = await page.evaluate("""async () => {
            await document.fonts.ready;
            const root = document.documentElement;
            const body = document.body;
            return {
                width: Math.max(window.innerWidth, root.scrollWidth, body?.scrollWidth || 0),
                height: Math.max(root.scrollHeight, body?.scrollHeight || 0)
            };
        }""")
        content_width = math.ceil(dimensions["width"])
        content_height = math.ceil(dimensions["height"])
        if content_width <= 0 or content_height <= 0:
            raise RuntimeError("无法取得查询页面的有效宽高。")
        # 页眉位于网页之外，不插入 DOM，不挤占原页面的可用宽度。
        url_lines = max(1, math.ceil(len(source_url) / max(1, content_width // 12)))
        header_height = 40 + url_lines * 18
        header = (
            '<div style="font-family: sans-serif; font-size: 12px; '
            'line-height: 18px; width: 100%; margin: 0 20px; '
            'color: #333; overflow-wrap: anywhere; word-break: break-all;">'
            f'<div>保存时间 / Saved at: {escape(saved_at)}</div>'
            f'<div>网址 / URL: {escape(source_url)}</div>'
            '</div>'
        )
        await page.emulate_media(media="screen")
        try:
            pdf_data = await page.pdf(
                width=f"{content_width + 40}px",
                height=f"{content_height + header_height + 24}px",
                scale=1,
                prefer_css_page_size=False,
                print_background=True,
                display_header_footer=True,
                header_template=header,
                footer_template=(
                    '<div style="font-size: 12px; width: 100%; text-align: center;">'
                    '<span class="pageNumber"></span> / '
                    '<span class="totalPages"></span></div>'
                ),
                margin={
                    "top": f"{header_height}px",
                    "bottom": "24px",
                    "left": "20px",
                    "right": "20px",
                },
            )
        finally:
            await page.emulate_media(media=None)
        if not pdf_data or not pdf_data.startswith(b"%PDF-"):
            raise RuntimeError("页面 PDF 未生成或格式无效。")
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(pdf_data)
        return [pdf_path.name], ""
    except Exception as exc:
        return [], f"{type(exc).__name__}: {exc}"


async def search_single_company(
    page,
    company_name: str,
    index: int,
    total: int,
    output_dir: Path,
) -> tuple[SearchRecord, Path, str]:
    """
    检索一个公司，并生成页面 PDF 及结构化记录。

    该函数会同时被：
    - 单次检索；
    - 批量检索

    共同调用，避免重复两套网页操作代码。
    """
    pdf_path = output_dir / company_screenshot_filename(
        index,
        company_name,
        COURT_OUTPUT_NAME,
        extension=".pdf",
    )

    record = SearchRecord(
        index=index,
        site_name=COURT_SITE_NAME,
        keyword=company_name,
        screenshot_file="",
        extra_fields={
            "页面PDF": "",
            "页面PDF状态": "尚未生成",
        },
    )

    try:
        await perform_court_search(
            page=page,
            company_name=company_name,
        )

        evidence_files, pdf_error = await capture_court_evidence(
            page,
            pdf_path,
        )

        record.mark_success(
            page_title=await page.title(),
            url=page.url,
        )
        record.evidence_files = evidence_files
        record.screenshot_file = (
            pdf_path.name
            if not pdf_error
            else ""
        )
        record.set_extra(
            页面PDF=(
                pdf_path.name
                if not pdf_error
                else ""
            ),
            页面PDF状态=(
                "已保存"
                if not pdf_error
                else f"保存失败：{pdf_error}"
            ),
        )

        if pdf_error:
            record.mark_failed(
                f"检索已完成，但页面PDF保存失败：{pdf_error}"
            )
            status_text = (
                f"【{index}/{total}】{company_name}：失败 - "
                f"页面PDF保存失败：{pdf_error}"
            )
        else:
            status_text = (
                f"【{index}/{total}】"
                f"{company_name}：成功"
            )

    except Exception as exc:
        record.mark_failed(exc)

        status_text = (
            f"【{index}/{total}】"
            f"{company_name}：失败 - {exc}"
        )

        # 即使检索失败，也尽量保存当前页面 PDF，
        # 方便判断是登录失效、验证码、网页异常还是网络错误。
        try:
            evidence_files, pdf_error = await capture_court_evidence(
                page,
                pdf_path,
            )
            record.evidence_files = evidence_files
            record.screenshot_file = (
                pdf_path.name
                if not pdf_error
                else ""
            )
            record.set_extra(
                页面PDF=(
                    pdf_path.name
                    if not pdf_error
                    else ""
                ),
                页面PDF状态=(
                    "已保存"
                    if not pdf_error
                    else f"保存失败：{pdf_error}"
                ),
            )

        except Exception as pdf_error:
            record.screenshot_file = ""
            record.set_extra(
                页面PDF状态=f"未生成：{pdf_error}",
            )

            print(
                "裁判文书网失败现场 PDF 保存失败："
                f"{pdf_error}"
            )

    return record, pdf_path, status_text


async def run_court_search_with_page(
    page,
    company_name: str,
):
    """
    中国裁判文书网单个公司检索入口。

    保留原函数名称和返回值结构，
    避免影响 app.py 和 Gradio。
    """
    company_name = company_name.strip()

    if not company_name:
        return None, None, "请输入公司名称。"

    output_dir = create_batch_output_dir(COURT_OUTPUT_NAME)

    record, pdf_path, _ = await search_single_company(
        page=page,
        company_name=company_name,
        index=1,
        total=1,
        output_dir=output_dir,
    )

    excel_path = write_records_to_excel(
        records=[record],
        excel_path=output_dir / "裁判文书网检索记录.xlsx",
    )

    message = (
        f"状态：{record.status}\n"
        f"保存目录：{output_dir}"
    )

    if record.error_message:
        message += (
            f"\n失败原因：{record.error_message}"
        )

    return (
        str(pdf_path)
        if pdf_path.exists()
        else None,
        str(excel_path)
        if excel_path.exists()
        else None,
        message,
    )


async def run_court_search_batch_with_page(
    page,
    company_names_text: str,
):
    """
    中国裁判文书网批量检索入口。

    支持：
    - 中文逗号；
    - 英文逗号；
    - 换行。
    """
    company_names = parse_keywords(
        company_names_text
    )

    if not company_names:
        return None, None, "请输入至少一个公司名称。"

    batch_dir = create_batch_output_dir(COURT_OUTPUT_NAME)

    records: list[SearchRecord] = []
    statuses: list[str] = []

    for index, company_name in enumerate(
        company_names,
        start=1,
    ):
        record, _, status_text = await search_single_company(
            page=page,
            company_name=company_name,
            index=index,
            total=len(company_names),
            output_dir=batch_dir,
        )

        records.append(record)
        statuses.append(status_text)

    excel_path = write_records_to_excel(
        records=records,
        excel_path=(
            batch_dir
            / "裁判文书网批量检索记录.xlsx"
        ),
    )

    zip_path = archive_output_dir(batch_dir, include_root=True)

    status_text = (
        "批量检索完成。\n"
        f"保存目录：{batch_dir}\n"
        f"压缩包：{zip_path}\n\n"
        + "\n".join(statuses)
    )

    return (
        zip_path,
        excel_path,
        status_text,
    )
