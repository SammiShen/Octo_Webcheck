import tempfile
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import quote

from runners.common.result_model import CheckStatus
from runners.securities.csrc_shixin_runner import (
    CsrcDishonestOutcome,
    _capture_failure_evidence,
    _capture_system_clock_evidence,
    _wait_for_user_verification_and_result,
    classify_csrc_dishonest_result_state,
    inspect_csrc_dishonest_manual_state,
    inspect_csrc_dishonest_result_state,
    is_csrc_dishonest_result_url,
    is_csrc_dishonest_url,
    normalize_csrc_dishonest_text,
    parse_csrc_dishonest_result_total,
    run_csrc_dishonest_batch_with_page,
    wait_for_stable_csrc_dishonest_result,
)


class CsrcDishonestTextAndUrlTests(unittest.TestCase):
    def test_normalizes_full_width_and_all_whitespace(self):
        self.assertEqual(
            normalize_csrc_dishonest_text(" 铂爵旅拍\n文化集团有限公司 "),
            "铂爵旅拍文化集团有限公司",
        )

    def test_accepts_only_official_query_platform(self):
        self.assertTrue(
            is_csrc_dishonest_url(
                "https://neris.csrc.gov.cn/shixinchaxun/"
            )
        )
        self.assertFalse(
            is_csrc_dishonest_url(
                "http://neris.csrc.gov.cn/shixinchaxun/"
            )
        )
        self.assertFalse(
            is_csrc_dishonest_url(
                "https://neris.csrc.gov.cn.example.test/shixinchaxun/"
            )
        )

    def test_result_url_must_echo_current_company(self):
        company = "铂爵旅拍文化集团有限公司"
        url = (
            "https://neris.csrc.gov.cn/shixinchaxun/searchResult?"
            f"obj_name={quote(company)}&real_cardnumber=&verification=token"
        )
        self.assertTrue(is_csrc_dishonest_result_url(url, company))
        self.assertFalse(is_csrc_dishonest_result_url(url, "其他公司"))

    def test_parses_official_pagination_total(self):
        self.assertEqual(
            parse_csrc_dishonest_result_total("共 1,234 条"),
            1234,
        )

    def test_unrelated_dates_are_not_result_totals(self):
        self.assertIsNone(
            parse_csrc_dishonest_result_total("处罚处理时间 2026-08-06")
        )


class CsrcDishonestClassifierTests(unittest.TestCase):
    @staticmethod
    def terminal_state(**overrides):
        state = {
            "official_domain": True,
            "result_page": True,
            "query_matches": True,
            "captcha_visible": False,
            "loading_visible": False,
            "explicit_no_hit": False,
            "displayed_total": None,
            "result_row_count": 0,
            "exact_match_count": 0,
            "site_error": False,
        }
        state.update(overrides)
        return state

    def test_exact_name_row_is_hit(self):
        outcome = classify_csrc_dishonest_result_state(
            self.terminal_state(
                displayed_total=2,
                result_row_count=2,
                exact_match_count=2,
            )
        )
        self.assertEqual(outcome.status, CheckStatus.HIT)
        self.assertEqual(outcome.result_count, 2)

    def test_explicit_no_record_page_is_no_hit(self):
        outcome = classify_csrc_dishonest_result_state(
            self.terminal_state(explicit_no_hit=True)
        )
        self.assertEqual(outcome.status, CheckStatus.NO_HIT)
        self.assertEqual(outcome.result_count, 0)

    def test_fuzzy_only_results_are_never_target_hit(self):
        outcome = classify_csrc_dishonest_result_state(
            self.terminal_state(
                displayed_total=3,
                result_row_count=3,
                exact_match_count=0,
            )
        )
        self.assertEqual(
            outcome.status,
            CheckStatus.PENDING_MANUAL_REVIEW,
        )
        self.assertIsNone(outcome.result_count)
        self.assertIn("NON_EXACT_RESULTS_ONLY", outcome.issues)

    def test_captcha_blocks_stale_no_hit_from_becoming_terminal(self):
        outcome = classify_csrc_dishonest_result_state(
            self.terminal_state(
                captcha_visible=True,
                explicit_no_hit=True,
            )
        )
        self.assertIsNone(outcome)

    def test_loading_table_is_not_parsed(self):
        outcome = classify_csrc_dishonest_result_state(
            self.terminal_state(
                loading_visible=True,
                result_row_count=1,
                exact_match_count=1,
            )
        )
        self.assertIsNone(outcome)

    def test_stale_company_result_is_not_terminal(self):
        outcome = classify_csrc_dishonest_result_state(
            self.terminal_state(
                query_matches=False,
                explicit_no_hit=True,
            )
        )
        self.assertIsNone(outcome)

    def test_site_error_is_never_no_hit(self):
        outcome = classify_csrc_dishonest_result_state(
            self.terminal_state(
                site_error=True,
                explicit_no_hit=True,
            )
        )
        self.assertEqual(outcome.status, CheckStatus.QUERY_FAILED)

    def test_positive_total_without_rows_needs_review(self):
        outcome = classify_csrc_dishonest_result_state(
            self.terminal_state(displayed_total=2)
        )
        self.assertEqual(
            outcome.status,
            CheckStatus.PENDING_MANUAL_REVIEW,
        )
        self.assertIn("RESULT_ROWS_NOT_IDENTIFIED", outcome.issues)


class CsrcDishonestManualVerificationTests(
    unittest.IsolatedAsyncioTestCase
):
    @staticmethod
    def make_page(url):
        page = type("Page", (), {})()
        page.url = url
        page.is_closed = Mock(return_value=False)
        page.wait_for_load_state = AsyncMock()
        page.bring_to_front = AsyncMock()
        return page

    async def test_result_tab_automatically_resumes_after_manual_captcha(self):
        company = "铂爵旅拍文化集团有限公司"
        home = self.make_page(
            "https://neris.csrc.gov.cn/shixinchaxun/"
        )
        result = self.make_page(
            "https://neris.csrc.gov.cn/shixinchaxun/searchResult?"
            f"obj_name={quote(company)}&real_cardnumber=&verification=token"
        )
        context = type("Context", (), {})()
        context.pages = [home]

        async def reveal_result(_milliseconds):
            if result not in context.pages:
                context.pages.append(result)

        home.wait_for_timeout = AsyncMock(side_effect=reveal_result)

        with patch(
            "runners.securities.csrc_shixin_runner."
            "inspect_csrc_dishonest_manual_state",
            new=AsyncMock(return_value={"captcha_visible": True}),
        ):
            selected, captcha_seen = (
                await _wait_for_user_verification_and_result(
                    context,
                    home,
                    company,
                    pages_before={home},
                    home_url_before=home.url,
                    timeout_ms=2_000,
                )
            )

        self.assertIs(selected, result)
        self.assertTrue(captcha_seen)
        result.bring_to_front.assert_awaited_once()

    async def test_other_company_result_tab_is_not_adopted(self):
        company = "铂爵旅拍文化集团有限公司"
        home = self.make_page(
            "https://neris.csrc.gov.cn/shixinchaxun/"
        )
        other = self.make_page(
            "https://neris.csrc.gov.cn/shixinchaxun/searchResult?"
            f"obj_name={quote('其他公司')}&verification=old"
        )
        context = type("Context", (), {"pages": [home, other]})()

        async def wait_past_deadline(_milliseconds):
            await __import__("asyncio").sleep(0.003)

        home.wait_for_timeout = AsyncMock(side_effect=wait_past_deadline)
        with (
            patch(
                "runners.securities.csrc_shixin_runner."
                "inspect_csrc_dishonest_manual_state",
                new=AsyncMock(return_value={"captcha_visible": True}),
            ),
            self.assertRaisesRegex(Exception, "当前企业结果页"),
        ):
            await _wait_for_user_verification_and_result(
                context,
                home,
                company,
                pages_before={home},
                home_url_before=home.url,
                timeout_ms=1,
            )


class CsrcDishonestBrowserScriptTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def assert_javascript_newline_is_escaped(script):
        if '.join("\n")' in script:
            raise AssertionError(
                "JavaScript 字符串中出现了未经转义的真实换行。"
            )
        if '.join("\\n")' not in script:
            raise AssertionError("JavaScript 未使用转义换行连接文本。")

    async def test_manual_captcha_inspection_uses_valid_javascript_string(self):
        page = type("Page", (), {})()
        page.url = "https://neris.csrc.gov.cn/shixinchaxun/"

        async def evaluate(script):
            self.assert_javascript_newline_is_escaped(script)
            return {
                "overlay_count": 1,
                "overlay_text": "请完成安全验证",
                "body_text": "请完成安全验证",
                "title": "失信查询平台",
                "ready_state": "complete",
            }

        page.evaluate = evaluate
        state = await inspect_csrc_dishonest_manual_state(page)
        self.assertTrue(state["captcha_visible"])

    async def test_result_inspection_uses_valid_javascript_string(self):
        company = "珠海极佳视界机器人有限公司"
        page = type("Page", (), {})()
        page.url = (
            "https://neris.csrc.gov.cn/shixinchaxun/searchResult?"
            f"obj_name={quote(company)}&verification=token"
        )

        async def evaluate(script):
            self.assert_javascript_newline_is_escaped(script)
            return {
                "body_text": "无符合条件记录",
                "inputs": [],
                "overlay_count": 0,
                "overlay_text": "",
                "loading_count": 0,
                "no_hit_texts": ["无符合条件记录"],
                "rows": [],
                "total_texts": [],
                "title": "失信查询平台",
                "ready_state": "complete",
            }

        page.evaluate = evaluate
        state = await inspect_csrc_dishonest_result_state(page, company)
        self.assertTrue(state["result_page"])
        self.assertTrue(state["query_matches"])
        self.assertTrue(state["explicit_no_hit"])


class CsrcDishonestStabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_requires_three_identical_terminal_snapshots(self):
        page = type("Page", (), {})()
        page.wait_for_timeout = AsyncMock()
        state = {
            "official_domain": True,
            "result_page": True,
            "query_matches": True,
            "captcha_visible": False,
            "loading_visible": False,
            "explicit_no_hit": True,
            "displayed_total": None,
            "result_row_count": 0,
            "exact_match_count": 0,
            "site_error": False,
            "signature": "stable-no-hit",
        }
        with patch(
            "runners.securities.csrc_shixin_runner."
            "inspect_csrc_dishonest_result_state",
            new=AsyncMock(return_value=state),
        ) as inspect:
            final_state, outcome = (
                await wait_for_stable_csrc_dishonest_result(
                    page,
                    "甲公司",
                    timeout_ms=2_000,
                )
            )

        self.assertEqual(final_state, state)
        self.assertEqual(outcome.status, CheckStatus.NO_HIT)
        self.assertEqual(inspect.await_count, 3)


class CsrcDishonestBatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_normal_first_company_continues_to_second_company(self):
        first_record = Mock(result_status=CheckStatus.NO_HIT)
        second_record = Mock(result_status=CheckStatus.NO_HIT)
        side_effect = [
            (first_record, {"company": "甲公司"}, "甲公司：NO_HIT", False),
            (second_record, {"company": "乙公司"}, "乙公司：NO_HIT", False),
        ]

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with (
                patch(
                    "runners.securities.csrc_shixin_runner."
                    "create_batch_output_dir",
                    return_value=output_dir,
                ),
                patch(
                    "runners.securities.csrc_shixin_runner."
                    "search_single_csrc_dishonest_company",
                    new=AsyncMock(side_effect=side_effect),
                ) as search,
                patch(
                    "runners.securities.csrc_shixin_runner."
                    "write_records_to_excel",
                    return_value=output_dir / "台账.xlsx",
                ),
                patch(
                    "runners.securities.csrc_shixin_runner."
                    "write_results_to_json",
                    return_value=output_dir / "结果.json",
                ),
                patch(
                    "runners.securities.csrc_shixin_runner."
                    "archive_output_dir",
                    return_value=output_dir.with_suffix(".zip"),
                ),
            ):
                _, _, _, message = await run_csrc_dishonest_batch_with_page(
                    context=Mock(),
                    page=Mock(),
                    company_names_text="甲公司\n乙公司",
                )

        self.assertEqual(search.await_count, 2)
        self.assertNotIn("已停止剩余企业", message)


class CsrcDishonestSystemClockEvidenceTests(
    unittest.IsolatedAsyncioTestCase
):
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
                    "runners.securities.csrc_shixin_runner."
                    "restore_browser_window",
                    new=AsyncMock(return_value=True),
                ) as restore,
                patch(
                    "runners.securities.csrc_shixin_runner."
                    "maximize_browser_window",
                    new=AsyncMock(return_value=True),
                ) as maximize,
                patch(
                    "runners.securities.csrc_shixin_runner."
                    "capture_full_screen_with_system_clock",
                    side_effect=fake_capture,
                ) as capture,
            ):
                maximized = await _capture_system_clock_evidence(page, target)

            self.assertTrue(maximized)
            self.assertEqual(target.read_bytes(), b"screen-with-clock")
            restore.assert_awaited_once_with(page, left=0, top=0)
            maximize.assert_awaited_once_with(page)
            capture.assert_called_once()

    async def test_failure_evidence_does_not_move_or_resize_browser(self):
        page = type("Page", (), {})()
        page.is_closed = Mock(return_value=False)
        page.bring_to_front = AsyncMock()
        page.evaluate = AsyncMock()
        page.wait_for_timeout = AsyncMock()

        with tempfile.TemporaryDirectory() as directory:
            directory_path = Path(directory)
            page_path = directory_path / "故障现场全页.png"
            clock_path = directory_path / "故障电脑时间现场.png"

            def fake_capture(path, *, reveal_delay_seconds):
                Path(path).write_bytes(b"failure-screen")

            with (
                patch(
                    "runners.securities.csrc_shixin_runner."
                    "_capture_page_with_header",
                    new=AsyncMock(),
                ),
                patch(
                    "runners.securities.csrc_shixin_runner."
                    "restore_browser_window",
                    new=AsyncMock(return_value=True),
                ) as restore,
                patch(
                    "runners.securities.csrc_shixin_runner."
                    "maximize_browser_window",
                    new=AsyncMock(return_value=True),
                ) as maximize,
                patch(
                    "runners.securities.csrc_shixin_runner."
                    "capture_full_screen_with_system_clock",
                    side_effect=fake_capture,
                ),
            ):
                evidence, error, maximized = await _capture_failure_evidence(
                    page,
                    page_path=page_path,
                    clock_path=clock_path,
                    moment=Mock(display="2026-08-07 14:35:56 +0800"),
                    company_name="珠海极佳视界机器人有限公司",
                )

            self.assertEqual(error, "")
            self.assertFalse(maximized)
            self.assertIn(clock_path.name, evidence)
            restore.assert_not_awaited()
            maximize.assert_not_awaited()
            page.evaluate.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
