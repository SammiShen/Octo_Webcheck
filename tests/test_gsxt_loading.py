import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from runners.common import output_manager
from runners.common.result_model import CheckStatus
from runners.enterprise import gsxt_runner as runner
from runners.enterprise.gsxt_batch_state import load_latest_gsxt_batch


class GsxtLoadingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        pause = patch.object(runner, 'COMPANY_PAUSE_SECONDS', (0, 0))
        pause.start()
        self.addCleanup(pause.stop)

    async def test_login_redirect_is_reported_as_login_required(self):
        page = SimpleNamespace(url='https://shiming.gsxt.gov.cn/socialuser-use-rllogin.html',
            evaluate=AsyncMock(side_effect=RuntimeError('Execution context was destroyed')))
        with self.assertRaises(runner.GsxtLoginRequiredError) as error:
            await runner._evaluate(page, 'document.title')
        self.assertEqual(runner.classify_gsxt_failure(error.exception),
                         (CheckStatus.PENDING_MANUAL_REVIEW, 'LOGIN_REQUIRED', True))

    async def test_navigation_during_dom_read_is_retried(self):
        page = SimpleNamespace(evaluate=AsyncMock(side_effect=[
            RuntimeError('Execution context was destroyed, most likely because of a navigation'),
            {'loaded': True},
        ]))
        with patch.object(runner, 'STATE_POLL_MS', 1):
            self.assertEqual(await runner._evaluate(page, 'document.title'), {'loaded': True})
        self.assertEqual(page.evaluate.await_count, 2)

    async def test_delayed_popup_is_used_instead_of_search_results(self):
        detail = SimpleNamespace(is_closed=lambda: False, wait_for_url=AsyncMock(),
                                 wait_for_load_state=AsyncMock(), bring_to_front=AsyncMock())
        page = SimpleNamespace(url='https://example.test/results',
                               evaluate=AsyncMock(return_value={'clicked': True}))
        page.context = SimpleNamespace(pages=[page])
        async def click(**kwargs):
            asyncio.get_running_loop().call_later(.005, page.context.pages.append, detail)
        control = SimpleNamespace(click=AsyncMock(side_effect=click))
        page.locator = Mock(return_value=control)
        with patch.object(runner, 'STATE_POLL_MS', 1):
            result = await runner._click_subject_candidate(page, runner.SubjectCandidate('甲', '91350100M000100Y43'))
        self.assertIs(result, detail)
        control.click.assert_awaited_once()
        detail.wait_for_url.assert_awaited_once()

    async def test_blocked_detail_popup_never_reuses_results_page(self):
        page = SimpleNamespace(url='https://example.test/results',
                               evaluate=AsyncMock(return_value={'clicked': True}),
                               locator=Mock(return_value=SimpleNamespace(click=AsyncMock())))
        page.context = SimpleNamespace(pages=[page])
        with patch.object(runner, 'STATE_TIMEOUT_MS', 5), patch.object(runner, 'STATE_POLL_MS', 1):
            with self.assertRaises(runner.GsxtPageLoadTimeout):
                await runner._click_subject_candidate(page, runner.SubjectCandidate('甲', '91350100M000100Y43'))

    async def test_stuck_renderer_is_cancelled_and_batch_can_pause(self):
        cancelled = asyncio.Event()
        async def stuck(*args):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        with patch.object(runner, 'STATE_TIMEOUT_MS', 10):
            with self.assertRaises(runner.GsxtPageLoadTimeout) as error:
                await runner._evaluate(SimpleNamespace(evaluate=stuck), 'document.title')
        self.assertTrue(cancelled.is_set())
        self.assertEqual(runner.classify_gsxt_failure(error.exception),
                         (CheckStatus.QUERY_FAILED, 'PAGE_LOAD_TIMEOUT', True))

    async def test_details_can_arrive_after_document_load(self):
        page = SimpleNamespace(evaluate=AsyncMock(side_effect=[
            {'name': False, 'code': False}, {'name': True, 'code': True},
        ]))
        with patch.object(runner, 'STATE_POLL_MS', 1):
            await runner._verify_detail_subject(page, runner.SubjectCandidate('甲公司', '91350100M000100Y43'))
        self.assertEqual(page.evaluate.await_count, 2)

    async def test_penalty_data_can_arrive_after_empty_framework(self):
        ready = dict(structure_ok=True, row_count=0, result_count=0, total_pages=0,
                     explicit_no_hit=True, signature='explicit empty')
        page = SimpleNamespace(wait_for_timeout=AsyncMock())
        with patch.object(runner, 'inspect_penalty_section', new=AsyncMock(side_effect=[
            {'structure_ok': False}, ready, ready, ready,
        ])):
            _, result = await runner.wait_for_stable_penalty_state(page)
        self.assertEqual(result.status, CheckStatus.NO_HIT)

    async def test_empty_unloaded_search_is_retryable_not_subject_absent(self):
        page = SimpleNamespace(wait_for_timeout=AsyncMock())
        with (patch.object(runner, 'STATE_TIMEOUT_MS', 1),
              patch.object(runner, '_detect_environment_check', new=AsyncMock(return_value=False)),
              patch.object(runner, 'inspect_gsxt_query_gate', new=AsyncMock(return_value={})),
              patch.object(runner, '_inspect_subject_candidates', new=AsyncMock(return_value=[]))):
            with self.assertRaises(runner.GsxtPageLoadTimeout):
                await runner.wait_for_gsxt_subject_candidates(page, '甲公司', 1, 2)

    async def test_closed_browser_stops_before_next_company(self):
        page = SimpleNamespace(url=runner.GSXT_URL)
        with (TemporaryDirectory() as directory,
              patch.object(output_manager, 'OUTPUT_ROOT', Path(directory)),
              patch.object(runner, 'validate_gsxt_home', new=AsyncMock(side_effect=RuntimeError('Target page, context or browser has been closed'))),
              patch.object(runner, '_capture_with_header', new=AsyncMock(side_effect=RuntimeError('closed'))),
              patch.object(runner, 'export_gsxt_dom_diagnostic', new=AsyncMock(side_effect=RuntimeError('closed')))):
            await runner.run_gsxt_penalty_batch_with_page(page, '甲\n乙\n丙')
            state = load_latest_gsxt_batch()
            self.assertEqual(state.pending_indices, [1, 2, 3])
            self.assertEqual(list(state.entries), [1])
            self.assertEqual(state.entries[1].record.issues, ['BROWSER_DISCONNECTED'])
            self.assertEqual(state.phase, 'paused')

    async def test_company_watchdog_saves_checkpoint_and_returns(self):
        async def stuck(**kwargs):
            await asyncio.Event().wait()
        with (TemporaryDirectory() as directory,
              patch.object(output_manager, 'OUTPUT_ROOT', Path(directory)),
              patch.object(runner, 'COMPANY_TIMEOUT_SECONDS', .01),
              patch.object(runner, 'search_single_company', side_effect=stuck)):
            result = await runner.run_gsxt_penalty_batch_with_page(SimpleNamespace(url=runner.GSXT_URL), '甲\n乙')
            state = load_latest_gsxt_batch()
            self.assertEqual(state.pending_indices, [1, 2])
            self.assertEqual(state.phase, 'paused')
            self.assertIn('点击「继续」', result[3])


if __name__ == '__main__':
    unittest.main()


class GsxtSearchRejectedTests(unittest.IsolatedAsyncioTestCase):
    SEARCH_PAGE = dict(search_page=True, ready_state='complete',
                       body_text_length=0, visible_element_count=0)

    def test_gate_classifies_http_error_and_blank_result_page(self):
        classify = runner.classify_gsxt_query_gate
        self.assertEqual(classify({**self.SEARCH_PAGE, 'response_status': 400}), 'SEARCH_REJECTED')
        self.assertEqual(classify({**self.SEARCH_PAGE, 'response_status': None}), 'SEARCH_BLANK')
        self.assertEqual(classify({**self.SEARCH_PAGE, 'ready_state': 'loading'}), '')
        self.assertEqual(classify({**self.SEARCH_PAGE, 'search_page': False}), '')
        self.assertEqual(classify({**self.SEARCH_PAGE, 'body_text_length': 300,
                                   'visible_element_count': 40, 'response_status': 200}), '')
        self.assertEqual(runner.classify_gsxt_failure(runner.GsxtSearchRejectedError('x')),
                         (CheckStatus.QUERY_FAILED, 'SEARCH_REJECTED', True))

    async def wait_with_gate(self, gate):
        page = SimpleNamespace(wait_for_timeout=AsyncMock())
        inspect = AsyncMock(return_value=gate)
        with (patch.object(runner, '_detect_environment_check', new=AsyncMock(return_value=False)),
              patch.object(runner, 'inspect_gsxt_query_gate', new=inspect),
              patch.object(runner, '_inspect_subject_candidates', new=AsyncMock(return_value=[]))):
            with self.assertRaises(runner.GsxtSearchRejectedError) as error:
                await runner.wait_for_gsxt_subject_candidates(page, '甲公司', 1, 1)
        return error.exception, inspect.await_count

    async def test_http_400_is_reported_immediately_not_after_timeout(self):
        error, polls = await self.wait_with_gate({**self.SEARCH_PAGE, 'response_status': 400})
        self.assertEqual(polls, 1)
        self.assertIn('HTTP 400', str(error))

    async def test_persistent_blank_result_page_is_rejected_quickly(self):
        _, polls = await self.wait_with_gate({**self.SEARCH_PAGE, 'response_status': None})
        self.assertEqual(polls, runner.SEARCH_BLANK_POLLS)
