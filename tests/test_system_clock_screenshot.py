from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runners.common.screenshot_manager import (
    capture_full_screen_with_system_clock,
)


class SystemClockScreenshotTests(unittest.TestCase):
    def test_macos_reveals_menu_bar_before_full_screen_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "screen.png"
            calls = []

            def fake_move():
                calls.append("move")

            def fake_sleep(seconds):
                calls.append(("sleep", seconds))

            def fake_capture(path):
                calls.append(("capture", Path(path)))
                return Path(path)

            with (
                patch(
                    "runners.common.screenshot_manager.sys.platform",
                    "darwin",
                ),
                patch(
                    "runners.common.screenshot_manager._move_macos_pointer_to_menu_bar",
                    side_effect=fake_move,
                ),
                patch(
                    "runners.common.screenshot_manager.time.sleep",
                    side_effect=fake_sleep,
                ),
                patch(
                    "runners.common.screenshot_manager.capture_full_screen",
                    side_effect=fake_capture,
                ),
            ):
                result = capture_full_screen_with_system_clock(
                    target,
                    reveal_delay_seconds=1.25,
                )

            self.assertEqual(result, target)
            self.assertEqual(
                calls,
                ["move", ("sleep", 1.25), ("capture", target)],
            )


if __name__ == "__main__":
    unittest.main()
