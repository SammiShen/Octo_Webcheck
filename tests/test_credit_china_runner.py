import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from runners.common.result_model import CheckStatus, SearchRecord
from runners.enterprise.credit_china_runner import (
    CREDIT_CHINA_HOME_URL,
    CREDIT_CHINA_PUBLICITY_URL,
    CREDIT_CHINA_URL,
    CreditChinaNavigationError,
    GOVERNMENT_PROCUREMENT_LABEL,
    GOVERNMENT_PROCUREMENT_RESULT_BOX_SELECTOR,
    GOVERNMENT_PROCUREMENT_ROOT_SELECTOR,
    GOVERNMENT_PROCUREMENT_SEARCH_BUTTON_SELECTOR,
    GOVERNMENT_PROCUREMENT_SEARCH_INPUT_SELECTOR,
    GOVERNMENT_PROCUREMENT_URL,
    NO_HIT_TEXT,
    PAGE_ROOT_SELECTOR,
    classify_credit_china_state,
    handle_credit_china_manual_captcha,
    prepare_credit_china_page,
    prepare_government_procurement_page,
    run_credit_china_search_batch_with_page,
    wait_for_credit_china_result,
)
from site_registry import (
    DISHONEST_JUDGMENT_DEBTORS,
    GOVERNMENT_PROCUREMENT_BLACKLIST,
    SERIOUS_DISHONEST_ENTITIES,
)


def state(**overrides):
    value = {
        "structure_ok": True,
        "current_keyword": "铂爵旅拍文化集团有限公司",
        "captcha_visible": False,
        "no_hit": False,
        "entity_names": [],
        "result_count": None,
        "error_text": "",
    }
    value.update(overrides)
    return value


class FakeResponse:
    def __init__(self, status):
        self.status = status


class FakeLocator:
    def __init__(self, count=1, visible=True, wait_error=None):
        self._count = count
        self._visible = visible
        self._wait_error = wait_error

    async def wait_for(self, **_kwargs):
        if self._wait_error is not None:
            raise self._wait_error

    async def count(self):
        return self._count

    async def is_visible(self):
        return self._visible

    def nth(self, _index):
        return self

    @property
    def first(self):
        return self

    async def click(self):
        return None

    async def bounding_box(self):
        return {"x": 100, "y": 100, "width": 200, "height": 40}

    async def fill(self, _value):
        return None


class FakeCreditChinaPage:
    def __init__(
        self,
        status=200,
        root_wait_error=None,
        home_entry_missing=False,
        duplicate_home_links=False,
        query_result_invisible=False,
        query_text_missing=False,
    ):
        self.url = "about:blank"
        self._response = FakeResponse(status)
        self._root_wait_error = root_wait_error
        self._home_entry_missing = home_entry_missing
        self._duplicate_home_links = duplicate_home_links
        self._query_result_invisible = query_result_invisible
        self._query_text_missing = query_text_missing
        self.visited_url = None
        self.requested_entries = []
        self.locator_requests = []
        self._navigation_step = 0

    async def goto(self, url, **_kwargs):
        self.url = url
        self.visited_url = url
        return self._response

    def get_by_text(self, text, exact=False):
        if text == "信息公示" and self._home_entry_missing:
            return FakeLocator(
                count=0,
                visible=False,
                wait_error=RuntimeError("missing home entry"),
            )
        if text == "查询结果" and self._query_result_invisible:
            return FakeLocator(count=1, visible=False)
        if text == "查询" and self._query_text_missing:
            return FakeLocator(count=0, visible=False)
        return FakeLocator()

    def get_by_role(self, role, name, exact=False):
        if role == "link" and exact:
            self.requested_entries.append(name)
        if name == "信息公示" and self._home_entry_missing:
            return FakeLocator(count=0, visible=False)
        if name == "信息公示" and self._duplicate_home_links:
            return FakeLocator(count=2, visible=True)
        return FakeLocator()

    def get_by_placeholder(self, _placeholder, exact=False):
        return FakeLocator(count=2, visible=True)

    async def wait_for_timeout(self, _timeout):
        return None

    async def wait_for_url(self, predicate, **_kwargs):
        target_url = (
            GOVERNMENT_PROCUREMENT_URL
            if GOVERNMENT_PROCUREMENT_LABEL in self.requested_entries
            else CREDIT_CHINA_URL
        )
        targets = [CREDIT_CHINA_PUBLICITY_URL, target_url]
        self.url = targets[self._navigation_step]
        self._navigation_step += 1
        if not predicate(self.url):
            raise RuntimeError("unexpected target")

    def locator(self, selector):
        self.locator_requests.append(selector)
        if selector == "#blackNameList":
            return FakeLocator(wait_error=self._root_wait_error)
        return FakeLocator()


class CreditChinaClassifierTests(unittest.TestCase):
    keyword = "铂爵旅拍文化集团有限公司"

    def test_exact_subject_name_is_hit(self):
        outcome = classify_credit_china_state(
            state(entity_names=[self.keyword], result_count=1),
            self.keyword,
        )

        self.assertEqual(outcome.status, CheckStatus.HIT)
        self.assertEqual(outcome.result_count, 1)

    def test_explicit_empty_message_is_no_hit(self):
        outcome = classify_credit_china_state(
            state(
                current_keyword="抖音有限公司",
                no_hit=True,
            ),
            "抖音有限公司",
        )

        self.assertEqual(outcome.status, CheckStatus.NO_HIT)
        self.assertEqual(outcome.result_count, 0)
        self.assertIn(NO_HIT_TEXT, outcome.detail)

    def test_captcha_has_priority_over_stale_no_hit_message(self):
        outcome = classify_credit_china_state(
            state(captcha_visible=True, no_hit=True),
            self.keyword,
        )

        self.assertEqual(
            outcome.status,
            CheckStatus.PENDING_MANUAL_REVIEW,
        )
        self.assertIn("CAPTCHA_REQUIRED", outcome.issues)

    def test_missing_structure_is_query_failed(self):
        outcome = classify_credit_china_state(
            state(structure_ok=False),
            self.keyword,
        )

        self.assertEqual(outcome.status, CheckStatus.QUERY_FAILED)
        self.assertIn("PAGE_STRUCTURE_CHANGED", outcome.issues)

    def test_site_error_is_query_failed_not_no_hit(self):
        outcome = classify_credit_china_state(
            state(no_hit=True, error_text="服务异常"),
            self.keyword,
        )

        self.assertEqual(outcome.status, CheckStatus.QUERY_FAILED)

    def test_result_for_different_subject_needs_review(self):
        outcome = classify_credit_china_state(
            state(entity_names=["另一家公司"], result_count=1),
            self.keyword,
        )

        self.assertEqual(
            outcome.status,
            CheckStatus.PENDING_MANUAL_REVIEW,
        )
        self.assertIn("RESULT_KEYWORD_MISMATCH", outcome.issues)

    def test_stale_keyword_is_not_a_terminal_result(self):
        outcome = classify_credit_china_state(
            state(current_keyword="上一家公司", no_hit=True),
            self.keyword,
        )

        self.assertIsNone(outcome)

    def test_visible_controls_without_result_are_still_loading(self):
        outcome = classify_credit_china_state(
            state(),
            self.keyword,
        )

        self.assertIsNone(outcome)


class CreditChinaNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_412_with_verified_page_structure_is_usable(self):
        page = FakeCreditChinaPage(status=412)

        response_status = await prepare_credit_china_page(page)

        self.assertEqual(response_status, 412)
        self.assertEqual(page.visited_url, CREDIT_CHINA_HOME_URL)
        self.assertEqual(
            page.requested_entries,
            ["信息公示", "严重失信主体名单查询"],
        )
        self.assertEqual(page.url, CREDIT_CHINA_URL)

    async def test_http_412_blank_homepage_is_reported_at_home(self):
        page = FakeCreditChinaPage(
            status=412,
            home_entry_missing=True,
        )

        with self.assertRaisesRegex(
            CreditChinaNavigationError,
            "信用中国首页.*HTTP 412",
        ):
            await prepare_credit_china_page(page)

    async def test_duplicate_visible_home_entries_use_verified_navigation(self):
        page = FakeCreditChinaPage(duplicate_home_links=True)

        response_status = await prepare_credit_china_page(page)

        self.assertEqual(response_status, 200)
        self.assertEqual(page.url, CREDIT_CHINA_URL)

    async def test_http_412_without_page_structure_is_navigation_error(self):
        page = FakeCreditChinaPage(
            status=412,
            root_wait_error=RuntimeError("missing root"),
        )

        with self.assertRaisesRegex(CreditChinaNavigationError, "HTTP 412"):
            await prepare_credit_china_page(page)

    async def test_government_procurement_uses_home_navigation(self):
        page = FakeCreditChinaPage()

        response_status = await prepare_government_procurement_page(page)

        self.assertEqual(response_status, 200)
        self.assertEqual(page.visited_url, CREDIT_CHINA_HOME_URL)
        self.assertIn(
            GOVERNMENT_PROCUREMENT_LABEL,
            page.requested_entries,
        )
        self.assertEqual(page.url, GOVERNMENT_PROCUREMENT_URL)

    async def test_procurement_initially_hidden_result_area_is_usable(self):
        page = FakeCreditChinaPage(query_result_invisible=True)

        response_status = await prepare_government_procurement_page(page)

        self.assertEqual(response_status, 200)
        self.assertEqual(page.url, GOVERNMENT_PROCUREMENT_URL)

    async def test_procurement_query_control_need_not_be_text_node(self):
        page = FakeCreditChinaPage(query_text_missing=True)

        response_status = await prepare_government_procurement_page(page)

        self.assertEqual(response_status, 200)
        self.assertEqual(page.url, GOVERNMENT_PROCUREMENT_URL)
        self.assertIn(
            GOVERNMENT_PROCUREMENT_ROOT_SELECTOR,
            page.locator_requests,
        )
        self.assertIn(
            GOVERNMENT_PROCUREMENT_SEARCH_INPUT_SELECTOR,
            page.locator_requests,
        )
        self.assertIn(
            GOVERNMENT_PROCUREMENT_SEARCH_BUTTON_SELECTOR,
            page.locator_requests,
        )
        self.assertIn(
            GOVERNMENT_PROCUREMENT_RESULT_BOX_SELECTOR,
            page.locator_requests,
        )
        self.assertNotIn(PAGE_ROOT_SELECTOR, page.locator_requests)


class CreditChinaManualCaptchaTests(unittest.IsolatedAsyncioTestCase):
    keyword = "铂爵旅拍文化集团有限公司"

    async def test_manual_confirmation_waits_past_visible_captcha(self):
        hit_state = state(
            entity_names=[self.keyword],
            result_count=1,
        )
        page = FakeCreditChinaPage()

        with patch(
            "runners.enterprise.credit_china_runner."
            "inspect_credit_china_state",
            new=AsyncMock(
                side_effect=[
                    state(captcha_visible=True),
                    hit_state,
                    hit_state,
                    hit_state,
                ]
            ),
        ):
            outcome = await wait_for_credit_china_result(
                page,
                self.keyword,
                timeout_ms=2_000,
                captcha_is_terminal=False,
            )

        self.assertEqual(outcome.status, CheckStatus.HIT)

    async def test_auto_resume_does_not_require_gradio_confirmation(self):
        hit_state = state(
            entity_names=[self.keyword],
            result_count=1,
        )

        with patch(
            "runners.enterprise.credit_china_runner."
            "inspect_credit_china_state",
            new=AsyncMock(
                side_effect=[
                    state(captcha_visible=True),
                    hit_state,
                    hit_state,
                    hit_state,
                ]
            ),
        ):
            outcome = await handle_credit_china_manual_captcha(
                page=FakeCreditChinaPage(),
                company_name=self.keyword,
                index=1,
                total=1,
                manual_captcha_handler=None,
                manual_wait_timeout_ms=2_000,
            )

        self.assertEqual(outcome.status, CheckStatus.HIT)

    async def test_auto_result_cancels_unpressed_fallback_control(self):
        hit_state = state(
            entity_names=[self.keyword],
            result_count=1,
        )
        fallback_started = False
        fallback_cancelled = False

        async def unpressed_fallback(_company, _index, _total):
            nonlocal fallback_started, fallback_cancelled
            fallback_started = True
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                fallback_cancelled = True
                raise

        with patch(
            "runners.enterprise.credit_china_runner."
            "inspect_credit_china_state",
            new=AsyncMock(
                side_effect=[
                    state(captcha_visible=True),
                    hit_state,
                    hit_state,
                    hit_state,
                ]
            ),
        ):
            outcome = await handle_credit_china_manual_captcha(
                page=FakeCreditChinaPage(),
                company_name=self.keyword,
                index=1,
                total=1,
                manual_captcha_handler=unpressed_fallback,
                manual_wait_timeout_ms=2_000,
            )

        self.assertEqual(outcome.status, CheckStatus.HIT)
        self.assertTrue(fallback_started)
        self.assertTrue(fallback_cancelled)

    async def test_auto_wait_timeout_never_becomes_no_hit(self):
        with patch(
            "runners.enterprise.credit_china_runner."
            "inspect_credit_china_state",
            new=AsyncMock(return_value=state(captcha_visible=True)),
        ):
            outcome = await handle_credit_china_manual_captcha(
                page=FakeCreditChinaPage(),
                company_name=self.keyword,
                index=1,
                total=1,
                manual_captcha_handler=None,
                manual_wait_timeout_ms=800,
            )

        self.assertEqual(
            outcome.status,
            CheckStatus.PENDING_MANUAL_REVIEW,
        )
        self.assertIn("CAPTCHA_NOT_CLEARED", outcome.issues)

    async def test_manual_timeout_stays_pending_review(self):
        async def timeout_handler(_company, _index, _total):
            return False

        outcome = await handle_credit_china_manual_captcha(
            page=FakeCreditChinaPage(),
            company_name=self.keyword,
            index=1,
            total=1,
            manual_captcha_handler=timeout_handler,
        )

        self.assertEqual(
            outcome.status,
            CheckStatus.PENDING_MANUAL_REVIEW,
        )
        self.assertIn("CAPTCHA_MANUAL_NOT_COMPLETED", outcome.issues)

class CreditChinaBatchTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def completed_record(check_type, index=1, company_name="甲公司"):
        record = SearchRecord(
            index=index,
            site_name="信用中国",
            keyword=company_name,
        )
        record.set_check_result(
            CheckStatus.NO_HIT,
            check_type=check_type,
            query_keyword=company_name,
        )
        return record

    async def test_execution_check_is_delegated_without_local_query(self):
        zip_path, excel_path, message = (
            await run_credit_china_search_batch_with_page(
                page=None,
                company_names_text="甲公司",
                enabled_checks=[DISHONEST_JUDGMENT_DEBTORS],
            )
        )

        self.assertIsNone(zip_path)
        self.assertIsNone(excel_path)
        self.assertIn("execution_disclosure", message)

    async def test_serious_check_requires_open_credit_china_page(self):
        result = await run_credit_china_search_batch_with_page(
            page=None,
            company_names_text="甲公司",
            enabled_checks=[SERIOUS_DISHONEST_ENTITIES],
        )

        self.assertEqual(result, (None, None, "请先点击「打开信用中国」。"))

    async def test_procurement_check_requires_open_credit_china_page(self):
        result = await run_credit_china_search_batch_with_page(
            page=None,
            company_names_text="甲公司",
            enabled_checks=[GOVERNMENT_PROCUREMENT_BLACKLIST],
        )

        self.assertEqual(result, (None, None, "请先点击「打开信用中国」。"))

    async def test_serious_module_only_runs_serious_check(self):
        record = self.completed_record(SERIOUS_DISHONEST_ENTITIES)
        serious_result = AsyncMock(return_value=(record, "严重失信完成"))
        procurement_result = AsyncMock()

        with (
            patch(
                "runners.enterprise.credit_china_runner."
                "create_batch_output_dir",
                return_value=Path("/tmp/serious-output"),
            ) as create_output,
            patch(
                "runners.enterprise.credit_china_runner."
                "search_serious_dishonest_entity",
                serious_result,
            ),
            patch(
                "runners.enterprise.credit_china_runner."
                "search_government_procurement_blacklist",
                procurement_result,
            ),
            patch(
                "runners.enterprise.credit_china_runner."
                "write_records_to_excel",
                return_value="/tmp/serious-output/严重失信主体名单检索记录.xlsx",
            ),
            patch(
                "runners.enterprise.credit_china_runner.archive_output_dir",
                return_value="/tmp/serious-output.zip",
            ),
        ):
            _, excel_path, message = (
                await run_credit_china_search_batch_with_page(
                    page=object(),
                    company_names_text="甲公司",
                    enabled_checks=[SERIOUS_DISHONEST_ENTITIES],
                )
            )

        serious_result.assert_awaited_once()
        procurement_result.assert_not_awaited()
        create_output.assert_called_once_with("信用中国")
        self.assertTrue(excel_path.endswith("严重失信主体名单检索记录.xlsx"))
        self.assertIn("信用中国（严重失信主体名单查询）批量检索完成", message)

    async def test_procurement_module_only_runs_procurement_check(self):
        record = self.completed_record(GOVERNMENT_PROCUREMENT_BLACKLIST)
        serious_result = AsyncMock()
        procurement_result = AsyncMock(
            return_value=(record, "政府采购完成")
        )

        with (
            patch(
                "runners.enterprise.credit_china_runner."
                "create_batch_output_dir",
                return_value=Path("/tmp/procurement-output"),
            ) as create_output,
            patch(
                "runners.enterprise.credit_china_runner."
                "search_serious_dishonest_entity",
                serious_result,
            ),
            patch(
                "runners.enterprise.credit_china_runner."
                "search_government_procurement_blacklist",
                procurement_result,
            ),
            patch(
                "runners.enterprise.credit_china_runner."
                "write_records_to_excel",
                return_value=(
                    "/tmp/procurement-output/"
                    "政府采购严重违法失信检索记录.xlsx"
                ),
            ),
            patch(
                "runners.enterprise.credit_china_runner.archive_output_dir",
                return_value="/tmp/procurement-output.zip",
            ),
        ):
            _, excel_path, message = (
                await run_credit_china_search_batch_with_page(
                    page=object(),
                    company_names_text="甲公司",
                    enabled_checks=[GOVERNMENT_PROCUREMENT_BLACKLIST],
                )
            )

        serious_result.assert_not_awaited()
        procurement_result.assert_awaited_once()
        create_output.assert_called_once_with("信用中国")
        self.assertTrue(
            excel_path.endswith("政府采购严重违法失信检索记录.xlsx")
        )
        self.assertIn(
            "信用中国（政府采购严重违法失信行为记录名单）批量检索完成",
            message,
        )

    async def test_combined_checks_keep_company_number_and_add_check_detail(self):
        serious_result = AsyncMock(
            side_effect=[
                (
                    self.completed_record(
                        SERIOUS_DISHONEST_ENTITIES,
                        index=1,
                        company_name="甲公司",
                    ),
                    "甲公司严重失信完成",
                ),
                (
                    self.completed_record(
                        SERIOUS_DISHONEST_ENTITIES,
                        index=2,
                        company_name="乙公司",
                    ),
                    "乙公司严重失信完成",
                ),
            ]
        )
        procurement_result = AsyncMock(
            side_effect=[
                (
                    self.completed_record(
                        GOVERNMENT_PROCUREMENT_BLACKLIST,
                        index=1,
                        company_name="甲公司",
                    ),
                    "甲公司政府采购完成",
                ),
                (
                    self.completed_record(
                        GOVERNMENT_PROCUREMENT_BLACKLIST,
                        index=2,
                        company_name="乙公司",
                    ),
                    "乙公司政府采购完成",
                ),
            ]
        )

        with (
            patch(
                "runners.enterprise.credit_china_runner."
                "create_batch_output_dir",
                return_value=Path("/tmp/combined-output"),
            ),
            patch(
                "runners.enterprise.credit_china_runner."
                "search_serious_dishonest_entity",
                serious_result,
            ),
            patch(
                "runners.enterprise.credit_china_runner."
                "search_government_procurement_blacklist",
                procurement_result,
            ),
            patch(
                "runners.enterprise.credit_china_runner."
                "write_records_to_excel",
                return_value="/tmp/combined-output/信用中国查询组检索记录.xlsx",
            ),
            patch(
                "runners.enterprise.credit_china_runner.archive_output_dir",
                return_value="/tmp/combined-output.zip",
            ),
        ):
            await run_credit_china_search_batch_with_page(
                page=object(),
                company_names_text="甲公司\n乙公司",
                enabled_checks=[
                    SERIOUS_DISHONEST_ENTITIES,
                    GOVERNMENT_PROCUREMENT_BLACKLIST,
                ],
            )

        self.assertEqual(
            [call.kwargs["index"] for call in serious_result.await_args_list],
            [1, 2],
        )
        self.assertEqual(
            [
                call.kwargs["filename_detail"]
                for call in serious_result.await_args_list
            ],
            ["严重失信主体名单", "严重失信主体名单"],
        )
        self.assertEqual(
            [
                call.kwargs["index"]
                for call in procurement_result.await_args_list
            ],
            [1, 2],
        )
        self.assertEqual(
            [
                call.kwargs["filename_detail"]
                for call in procurement_result.await_args_list
            ],
            ["政府采购严重违法失信", "政府采购严重违法失信"],
        )


if __name__ == "__main__":
    unittest.main()
