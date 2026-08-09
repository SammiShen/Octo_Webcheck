from pathlib import Path
import ast
import unittest
from unittest.mock import AsyncMock

from runners.common.browser_manager import (
    build_cdp_browser_command,
    maximize_browser_window,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class BrowserCommandTests(unittest.TestCase):
    def test_credit_china_chrome_command_has_no_automation_launch_flags(self):
        command = build_cdp_browser_command(
            executable=Path(
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
            ),
            host="127.0.0.1",
            port=9777,
            profile_dir=Path("/tmp/octo-credit-profile"),
            initial_url="https://www.creditchina.gov.cn/",
        )

        self.assertIn("--remote-debugging-address=127.0.0.1", command)
        self.assertIn("--remote-debugging-port=9777", command)
        self.assertNotIn("--no-sandbox", command)
        self.assertNotIn("--enable-automation", command)
        self.assertEqual(command[-1], "https://www.creditchina.gov.cn/")


class CreditChinaBrowserWiringTests(unittest.TestCase):
    def test_credit_china_opener_uses_system_chrome_not_edge(self):
        source = (PROJECT_ROOT / "app.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        opener = next(
            node
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "open_credit_china_browser"
        )
        used_names = {
            node.id
            for node in ast.walk(opener)
            if isinstance(node, ast.Name)
        }
        string_values = {
            node.value
            for node in ast.walk(opener)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
        }

        self.assertIn("find_system_chrome_executable", used_names)
        self.assertNotIn("find_system_edge_executable", used_names)
        self.assertIn("_credit_china_chrome_process", used_names)
        self.assertNotIn("_credit_china_edge_process", used_names)
        self.assertTrue(any("Google Chrome" in text for text in string_values))
        self.assertFalse(
            any("Microsoft Edge" in text for text in string_values)
        )

    def test_credit_china_uses_dedicated_chrome_profile_and_port(self):
        source = (PROJECT_ROOT / "app.py").read_text(encoding="utf-8")

        self.assertIn('"credit_china_chrome_profile"', source)
        self.assertIn("CREDIT_CHINA_CDP_PORT = 9777", source)


class BrowserWindowTests(unittest.IsolatedAsyncioTestCase):
    async def test_maximize_uses_cdp_maximized_state(self):
        session = type("Session", (), {})()
        session.send = AsyncMock(side_effect=[
            {"windowId": 17},
            {},
        ])
        context = type("Context", (), {})()
        context.new_cdp_session = AsyncMock(return_value=session)
        page = type("Page", (), {"context": context})()

        succeeded = await maximize_browser_window(page)

        self.assertTrue(succeeded)
        self.assertEqual(
            session.send.await_args_list[1].args,
            (
                "Browser.setWindowBounds",
                {
                    "windowId": 17,
                    "bounds": {"windowState": "maximized"},
                },
            ),
        )


if __name__ == "__main__":
    unittest.main()
