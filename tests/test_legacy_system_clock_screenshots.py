import ast
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from runners.judicial.wenshu_runner import capture_court_evidence
from runners.judicial.zhixing_runner import capture_current_zx_screen


PROJECT_ROOT = Path(__file__).resolve().parents[1]
LEGACY_MENU_BAR_REVEAL_MODULES = (
    "runners/miit_runner.py",
    "runners/judicial/wenshu_runner.py",
    "runners/regulatory/cac_runner.py",
    "runners/enterprise/credit_china_runner.py",
    "runners/enterprise/gsxt_runner.py",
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


class CourtSystemClockEvidenceTests(unittest.IsolatedAsyncioTestCase):
    def test_court_module_does_not_use_webpage_capture(self):
        source = (
            PROJECT_ROOT / "runners/judicial/wenshu_runner.py"
        ).read_text(encoding="utf-8")

        self.assertNotIn("capture_page_screenshot", source)
        self.assertNotIn("网页完整截图", source)

    async def test_saves_only_system_clock_screen_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            screenshot_path = Path(directory) / "屏幕截图.png"
            page = AsyncMock()

            def fake_screen_capture(path):
                Path(path).write_bytes(b"clock")
                return Path(path)

            with patch(
                "runners.judicial.wenshu_runner.capture_full_screen_with_system_clock",
                side_effect=fake_screen_capture,
            ):
                evidence, error = await capture_court_evidence(
                    page,
                    screenshot_path,
                )

            self.assertEqual(error, "")
            self.assertEqual(evidence, [screenshot_path.name])
            page.bring_to_front.assert_awaited_once()
            page.wait_for_timeout.assert_awaited_once_with(800)

    async def test_screen_capture_failure_returns_no_webpage_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            screenshot_path = Path(directory) / "屏幕截图.png"
            page = AsyncMock()

            with patch(
                "runners.judicial.wenshu_runner.capture_full_screen_with_system_clock",
                side_effect=RuntimeError("没有屏幕录制权限"),
            ):
                evidence, error = await capture_court_evidence(
                    page,
                    screenshot_path,
                )

            self.assertEqual(evidence, [])
            self.assertIn("没有屏幕录制权限", error)
            self.assertFalse(screenshot_path.exists())


if __name__ == "__main__":
    unittest.main()
