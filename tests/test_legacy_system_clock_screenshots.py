import ast
import zipfile

from openpyxl import load_workbook
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from runners.judicial.wenshu_runner import (
    capture_court_evidence,
    run_court_search_batch_with_page,
    search_single_company,
)
from runners.judicial.zhixing_runner import capture_current_zx_screen


PROJECT_ROOT = Path(__file__).resolve().parents[1]
LEGACY_MENU_BAR_REVEAL_MODULES = (
    "runners/miit_runner.py",
    "runners/regulatory/cac_runner.py",
    "runners/enterprise/credit_china_runner.py",
)


class LegacySystemClockWiringTests(unittest.TestCase):
    def test_legacy_modules_use_menu_bar_revealing_capture(self):
        for relative_path in LEGACY_MENU_BAR_REVEAL_MODULES:
            with self.subTest(module=relative_path):
                source = (PROJECT_ROOT / relative_path).read_text(
                    encoding="utf-8"
                )
                tree = ast.parse(source)
                used_names = {
                    node.id
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Name)
                }

                self.assertIn(
                    "capture_full_screen_with_system_clock",
                    used_names,
                )
                self.assertNotIn("capture_full_screen", used_names)


class ExecutionScreenCaptureTests(unittest.TestCase):
    def test_execution_module_uses_plain_screen_capture_only(self):
        source = (
            PROJECT_ROOT / "runners/judicial/zhixing_runner.py"
        ).read_text(encoding="utf-8")

        self.assertIn("capture_full_screen", source)
        self.assertNotIn("capture_full_screen_with_system_clock", source)
        self.assertNotIn("capture_page_screenshot", source)
        self.assertNotIn("restore_browser_window", source)
        self.assertNotIn("EVIDENCE_WINDOW_", source)

    def test_plain_capture_has_no_page_or_window_argument(self):
        with tempfile.TemporaryDirectory() as directory:
            screenshot_path = Path(directory) / "执行信息公开网.png"

            def fake_screen_capture(path):
                Path(path).write_bytes(b"screen")
                return Path(path)

            with patch(
                "runners.judicial.zhixing_runner.capture_full_screen",
                side_effect=fake_screen_capture,
            ) as screen_capture:
                result = capture_current_zx_screen(screenshot_path)

            self.assertEqual(result, screenshot_path)
            screen_capture.assert_called_once_with(screenshot_path)
            self.assertEqual(screenshot_path.read_bytes(), b"screen")


class CourtPdfEvidenceTests(unittest.IsolatedAsyncioTestCase):
    def make_page(self):
        page = AsyncMock()
        page.url = 'https://wenshu.court.gov.cn/results?name=甲公司&value=<test>'
        page.pdf.return_value = b"%PDF-1.4\nfixture"
        page.evaluate.return_value = {"width": 1440, "height": 1800}
        page.title.return_value = "查询结果"
        return page

    async def test_pdf_has_time_full_url_and_no_screen_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "页面.pdf"
            page = self.make_page()
            evidence, error = await capture_court_evidence(page, pdf_path)

            self.assertEqual(error, "")
            self.assertEqual(evidence, [pdf_path.name])
            self.assertEqual(pdf_path.read_bytes(), page.pdf.return_value)
            options = page.pdf.call_args.kwargs
            self.assertTrue(options["display_header_footer"])
            self.assertTrue(options["print_background"])
            self.assertNotIn("format", options)
            self.assertEqual(options["width"], "1480px")
            top = int(options["margin"]["top"].removesuffix("px"))
            self.assertEqual(options["height"], f"{1800 + top + 24}px")
            page.set_viewport_size.assert_not_called()
            header = options["header_template"]
            self.assertIn("https://wenshu.court.gov.cn/results?name=甲公司&amp;value=&lt;test&gt;", header)
            self.assertRegex(header, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}")
            page.screenshot.assert_not_called()
            self.assertEqual(page.emulate_media.call_args.kwargs, {"media": None})

    async def test_pdf_failure_restores_media_and_returns_no_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "页面.pdf"
            page = self.make_page()
            page.pdf.side_effect = RuntimeError("PDF 导出失败")
            evidence, error = await capture_court_evidence(page, pdf_path)
            self.assertEqual(evidence, [])
            self.assertIn("PDF 导出失败", error)
            self.assertFalse(pdf_path.exists())
            self.assertEqual(page.emulate_media.call_args.kwargs, {"media": None})

    async def test_invalid_pdf_is_not_saved(self):
        with tempfile.TemporaryDirectory() as directory:
            for data in (b"", b"not a PDF"):
                with self.subTest(data=data):
                    page = self.make_page()
                    page.pdf.return_value = data
                    pdf_path = Path(directory) / "页面.pdf"
                    evidence, error = await capture_court_evidence(page, pdf_path)
                    self.assertEqual(evidence, [])
                    self.assertIn("格式无效", error)
                    self.assertFalse(pdf_path.exists())

    async def test_batch_zip_and_excel_reference_each_company_pdf(self):
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory) / "裁判文书网"
            page = self.make_page()
            with patch(
                "runners.judicial.wenshu_runner.create_batch_output_dir",
                return_value=output_dir,
            ), patch(
                "runners.judicial.wenshu_runner.perform_court_search",
                new_callable=AsyncMock,
            ) as search:
                zip_path, excel_path, status = await run_court_search_batch_with_page(
                    page, "甲公司，乙公司"
                )
            self.assertEqual(search.await_count, 2)
            self.assertNotIn("失败", status)
            expected = ["001_甲公司_裁判文书网.pdf", "002_乙公司_裁判文书网.pdf"]
            with zipfile.ZipFile(zip_path) as archive:
                names = archive.namelist()
                for filename in expected:
                    self.assertIn(f"裁判文书网/{filename}", names)
                self.assertFalse(any(name.endswith(".png") for name in names))
            workbook = load_workbook(excel_path)
            rows = list(workbook.active.values)
            headers = rows[0]
            for row, filename in zip(rows[1:], expected):
                record = dict(zip(headers, row))
                self.assertEqual(record["页面PDF"], filename)
                self.assertEqual(record["页面PDF状态"], "已保存")
                self.assertEqual(record["状态"], "成功")
            workbook.close()

    async def test_export_failure_marks_search_failed(self):
        with tempfile.TemporaryDirectory() as directory:
            page = self.make_page()
            page.pdf.side_effect = RuntimeError("PDF 导出失败")
            with patch(
                "runners.judicial.wenshu_runner.perform_court_search",
                new_callable=AsyncMock,
            ):
                record, pdf_path, status = await search_single_company(
                    page, "甲公司", 1, 1, Path(directory)
                )
            self.assertEqual(record.status, "失败")
            self.assertEqual(record.evidence_files, [])
            self.assertIn("PDF", status)
            self.assertFalse(pdf_path.exists())

    async def test_search_failure_preserves_current_page_as_pdf(self):
        with tempfile.TemporaryDirectory() as directory:
            page = self.make_page()
            with patch(
                "runners.judicial.wenshu_runner.perform_court_search",
                new_callable=AsyncMock,
                side_effect=RuntimeError("登录失效"),
            ):
                record, pdf_path, status = await search_single_company(
                    page, "甲公司", 1, 1, Path(directory)
                )
            self.assertEqual(record.status, "失败")
            self.assertIn("登录失效", status)
            self.assertEqual(record.evidence_files, [pdf_path.name])
            self.assertTrue(pdf_path.exists())


if __name__ == "__main__":
    unittest.main()
