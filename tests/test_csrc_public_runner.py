import tempfile
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, patch

from runners.common.result_model import CheckStatus
from runners.securities.csrc_public_runner import (
    CsrcOutcome,
    _capture_system_clock_evidence,
    _wait_for_result_page,
    classify_csrc_result_state,
    is_csrc_url,
    normalize_csrc_text,
    parse_csrc_result_count,
    wait_for_stable_csrc_result,
)


class CsrcTextAndDomainTests(unittest.TestCase):
    def test_normalizes_full_width_and_whitespace(self):
        self.assertEqual(
            normalize_csrc_text(" 小米科技有限责任公司\n"),
            "小米科技有限责任公司",
        )

    def test_only_official_csrc_domains_are_accepted(self):
        self.assertTrue(is_csrc_url("https://www.csrc.gov.cn/"))
        self.assertTrue(is_csrc_url("https://neris.csrc.gov.cn/"))
        self.assertFalse(is_csrc_url("https://csrc.gov.cn.example.test/"))
        self.assertFalse(is_csrc_url("https://evilcsrc.gov.cn.example/"))

    def test_parses_result_count_shown_in_user_screenshot(self):
        self.assertEqual(
            parse_csrc_result_count("相关结果1个"),
            1,
        )

    def test_parses_grouped_result_count(self):
        self.assertEqual(
            parse_csrc_result_count("相关结果 1,234 个"),
            1234,
        )

    def test_unrelated_numbers_are_not_treated_as_result_count(self):
        self.assertIsNone(
            parse_csrc_result_count("发布日期 2016-10-21")
        )


class CsrcClassifierTests(unittest.TestCase):
    def test_positive_count_is_hit(self):
        outcome = classify_csrc_result_state({
            "official_domain": True,
            "query_matches": True,
            "result_count": 1,
        })
        self.assertEqual(outcome.status, CheckStatus.HIT)
        self.assertEqual(outcome.result_count, 1)

    def test_explicit_zero_is_no_hit(self):
        outcome = classify_csrc_result_state({
            "official_domain": True,
            "query_matches": True,
            "result_count": 0,
            "explicit_no_hit": True,
        })
        self.assertEqual(outcome.status, CheckStatus.NO_HIT)
        self.assertEqual(outcome.result_count, 0)

    def test_stale_keyword_is_not_terminal(self):
        self.assertIsNone(classify_csrc_result_state({
            "official_domain": True,
            "query_matches": False,
            "result_count": 3,
        }))

    def test_manual_verification_is_pending_review(self):
        outcome = classify_csrc_result_state({
            "official_domain": True,
            "manual_review_required": True,
            "query_matches": True,
            "result_count": 2,
        })
        self.assertEqual(
            outcome.status,
            CheckStatus.PENDING_MANUAL_REVIEW,
        )

    def test_site_error_is_never_no_hit(self):
        outcome = classify_csrc_result_state({
            "official_domain": True,
            "site_error": True,
            "query_matches": True,
            "result_count": 0,
        })
        self.assertEqual(outcome.status, CheckStatus.QUERY_FAILED)


class CsrcStabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_requires_three_identical_terminal_snapshots(self):
        page = type("Page", (), {})()
        page.wait_for_timeout = AsyncMock()
        state = {
            "official_domain": True,
            "query_matches": True,
            "result_count": 1,
            "signature": "stable-result",
        }
        with patch(
            "runners.securities.csrc_public_runner.inspect_csrc_result_state",
            new=AsyncMock(return_value=state),
        ) as inspect:
            final_state, outcome = await wait_for_stable_csrc_result(
                page,
                "甲公司",
                timeout_ms=2_000,
            )

        self.assertEqual(final_state, state)
        self.assertEqual(outcome.status, CheckStatus.HIT)
        self.assertEqual(inspect.await_count, 3)


class CsrcResultPageSelectionTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def make_page(url):
        page = type("Page", (), {})()
        page.url = url
        page.is_closed = Mock(return_value=False)
        page.wait_for_load_state = AsyncMock()
        page.bring_to_front = AsyncMock()
        page.wait_for_timeout = AsyncMock()
        return page

    async def test_selects_new_csrc_result_tab(self):
        home = self.make_page("https://www.csrc.gov.cn/")
        result = self.make_page("https://www.csrc.gov.cn/guestweb4/s")
        context = type("Context", (), {"pages": [home, result]})()

        selected = await _wait_for_result_page(
            context,
            home,
            pages_before={home},
            home_url_before=home.url,
            timeout_ms=1_000,
        )

        self.assertIs(selected, result)
        result.bring_to_front.assert_awaited_once()

    async def test_accepts_same_tab_navigation(self):
        home = self.make_page("https://www.csrc.gov.cn/guestweb4/s")
        context = type("Context", (), {"pages": [home]})()

        selected = await _wait_for_result_page(
            context,
            home,
            pages_before={home},
            home_url_before="https://www.csrc.gov.cn/",
            timeout_ms=1_000,
        )

        self.assertIs(selected, home)


class CsrcSystemClockEvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_maximizes_and_reveals_menu_bar_before_capture(self):
        page = type("Page", (), {})()
        page.bring_to_front = AsyncMock()
        page.evaluate = AsyncMock()
        page.wait_for_timeout = AsyncMock()

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "电脑时间现场.png"

            def fake_capture(path, *, reveal_delay_seconds):
                self.assertEqual(reveal_delay_seconds, 1.5)
                Path(path).write_bytes(b"screen-with-clock")

            with (
                patch(
                    "runners.securities.csrc_public_runner.restore_browser_window",
                    new=AsyncMock(return_value=True),
                ) as restore,
                patch(
                    "runners.securities.csrc_public_runner.maximize_browser_window",
                    new=AsyncMock(return_value=True),
                ) as maximize,
                patch(
                    "runners.securities.csrc_public_runner.capture_full_screen_with_system_clock",
                    side_effect=fake_capture,
                ) as capture,
            ):
                maximized = await _capture_system_clock_evidence(page, target)

            self.assertTrue(maximized)
            self.assertEqual(target.read_bytes(), b"screen-with-clock")
            restore.assert_awaited_once_with(page, left=0, top=0)
            maximize.assert_awaited_once_with(page)
            capture.assert_called_once()


if __name__ == "__main__":
    unittest.main()
