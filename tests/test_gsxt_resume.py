import asyncio
import ast
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import zipfile

from openpyxl import load_workbook
from runners.common import output_manager
from runners.common.result_model import CheckStatus, SearchRecord
from runners.common.runner_utils import parse_keywords
from runners.enterprise.gsxt_batch_state import (
    CHECKPOINT_NAME, GsxtBatchState, load_latest_gsxt_batch,
)
from runners.enterprise import gsxt_runner as runner
from runners.enterprise.gsxt_home_health import GsxtHomeState


class GsxtResumeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.patch_root = patch.object(output_manager, "OUTPUT_ROOT", self.root)
        self.patch_root.start()
        self.addCleanup(self.patch_root.stop)
        self.patch_pause = patch.object(runner, "COMPANY_PAUSE_SECONDS", (0, 0))
        self.patch_pause.start()
        self.addCleanup(self.patch_pause.stop)
        self.page = SimpleNamespace(url=runner.GSXT_URL)

    def result(self, kwargs, status=CheckStatus.NO_HIT, *, issues=(), stop=False):
        filename = f'{kwargs["index"]:03d}_{kwargs["company_name"]}.png'
        (kwargs['output_dir'] / filename).write_bytes(b'original evidence')
        record = SearchRecord(
            index=kwargs['index'], site_name=runner.GSXT_SITE_NAME,
            keyword=kwargs['company_name'], check_type=runner.GSXT_CHECK_TYPE,
            screenshot_file=filename,
        )
        record.set_check_result(status, issues=list(issues), evidence_files=[filename])
        return record, runner._json_result(record), f'【{record.index}/{kwargs["total"]}】{record.keyword}：{status.value}', stop

    async def test_rejected_search_cools_down_and_retries_same_company_once(self):
        calls = []

        async def rejected_then_ok(**kwargs):
            calls.append(kwargs['reuse_current_home'])
            if len(calls) == 1:
                return self.result(kwargs, CheckStatus.QUERY_FAILED, issues=['SEARCH_REJECTED'], stop=True)
            return self.result(kwargs)

        with (patch.object(runner, 'search_single_company', side_effect=rejected_then_ok),
              patch.object(runner, '_wait_with_countdown', new=AsyncMock()) as wait):
            await runner.run_gsxt_penalty_batch_with_page(self.page, '甲')
        state = load_latest_gsxt_batch()
        self.assertEqual(calls, [True, False])
        wait.assert_awaited_once()
        self.assertEqual(wait.await_args.args[0], runner.SEARCH_REJECTED_COOLDOWN_SECONDS)
        self.assertEqual(state.phase, 'completed')
        self.assertEqual(state.entries[1].record.result_status, CheckStatus.NO_HIT)

    async def test_repeated_rejection_pauses_batch_after_one_retry(self):
        async def always_rejected(**kwargs):
            return self.result(kwargs, CheckStatus.QUERY_FAILED, issues=['SEARCH_REJECTED'], stop=True)

        with (patch.object(runner, 'search_single_company', side_effect=always_rejected) as search,
              patch.object(runner, '_wait_with_countdown', new=AsyncMock())):
            await runner.run_gsxt_penalty_batch_with_page(self.page, '甲，乙')
        state = load_latest_gsxt_batch()
        self.assertEqual(search.await_count, 1 + runner.SEARCH_REJECTED_RETRIES)
        self.assertEqual(state.phase, 'paused')
        self.assertEqual(state.pending_indices, [1, 2])

    async def test_short_pause_only_between_companies(self):
        with (patch.object(runner, 'search_single_company', side_effect=lambda **kw: self.result(kw)),
              patch.object(runner, '_wait_with_countdown', new=AsyncMock()) as wait):
            await runner.run_gsxt_penalty_batch_with_page(self.page, '甲，乙，丙')
        self.assertEqual(wait.await_count, 2)
        low, high = runner.COMPANY_PAUSE_SECONDS
        for call in wait.await_args_list:
            self.assertTrue(low <= call.args[0] <= high)

    async def test_restart_resumes_failed_company_and_keeps_original_indices_and_evidence(self):
        async def interrupted(**kwargs):
            if kwargs['index'] == 2:
                return self.result(kwargs, CheckStatus.PENDING_MANUAL_REVIEW, issues=['LOGIN_REQUIRED'], stop=True)
            return self.result(kwargs)
        with patch.object(runner, 'search_single_company', side_effect=interrupted):
            first = await runner.run_gsxt_penalty_batch_with_page(self.page, '甲，乙，丙')
        state = load_latest_gsxt_batch()  # 从磁盘恢复，不复用运行中的对象。
        directory = state.output_dir
        self.assertEqual(state.pending_indices, [2, 3])
        self.assertEqual(state.entries[1].record.result_status, CheckStatus.NO_HIT)
        original = (directory / '001_甲.png').read_bytes()
        with patch.object(runner, 'search_single_company', side_effect=lambda **kw: self.result(kw)) as search:
            zip_path, excel_path, json_path, message = await runner.run_gsxt_penalty_batch_with_page(
                self.page, '甲，乙，丙', batch_state=state,
            )
        self.assertEqual([c.kwargs['index'] for c in search.call_args_list], [2, 3])
        self.assertEqual([c.kwargs['reuse_current_home'] for c in search.call_args_list], [True, False])
        self.assertTrue(all(c.kwargs['output_dir'] == directory for c in search.call_args_list))
        self.assertEqual((directory / '001_甲.png').read_bytes(), original)
        self.assertEqual(json.loads(Path(json_path).read_text())[0]['company'], '甲')
        self.assertEqual(len(json.loads(Path(json_path).read_text())), 3)
        workbook = load_workbook(excel_path)
        rows = list(workbook.active.values)
        workbook.close()
        self.assertEqual([row[0] for row in rows[1:]], [1, 2, 3])
        self.assertEqual(len(rows), 4)
        with zipfile.ZipFile(zip_path) as archive:
            self.assertIn(f'{runner.GSXT_OUTPUT_NAME}/001_甲.png', archive.namelist())
        self.assertEqual(load_latest_gsxt_batch().pending_indices, [])
        self.assertIn('本批次已处理完毕', message)

    async def test_non_stopping_failure_is_retried_without_repeating_later_success(self):
        async def first(**kw):
            return self.result(kw, CheckStatus.QUERY_FAILED if kw['index'] == 2 else CheckStatus.NO_HIT)
        with patch.object(runner, 'search_single_company', side_effect=first):
            await runner.run_gsxt_penalty_batch_with_page(self.page, '甲，乙，丙')
        state = load_latest_gsxt_batch()
        self.assertEqual(state.pending_indices, [2])
        with patch.object(runner, 'search_single_company', side_effect=lambda **kw: self.result(kw)) as search:
            await runner.run_gsxt_penalty_batch_with_page(self.page, '甲，乙，丙', batch_state=state)
        self.assertEqual([c.kwargs['index'] for c in search.call_args_list], [2])

    async def test_unexpected_exception_keeps_finished_company_and_exports_partial_results(self):
        async def fail(**kw):
            if kw['index'] == 2:
                raise RuntimeError('browser connection lost')
            return self.result(kw)
        with patch.object(runner, 'search_single_company', side_effect=fail):
            zip_path, excel, result, message = await runner.run_gsxt_penalty_batch_with_page(self.page, '甲，乙，丙')
        state = load_latest_gsxt_batch()
        self.assertEqual(state.pending_indices, [2, 3])
        self.assertEqual(state.phase, 'paused')
        self.assertIn('browser connection lost', message)
        self.assertTrue(Path(excel).exists())
        self.assertTrue(Path(zip_path).exists())

    async def test_cancelled_task_can_resume_after_restart(self):
        async def cancel(**kw):
            if kw['index'] == 2:
                raise asyncio.CancelledError()
            return self.result(kw)
        with patch.object(runner, 'search_single_company', side_effect=cancel):
            with self.assertRaises(asyncio.CancelledError):
                await runner.run_gsxt_penalty_batch_with_page(self.page, '甲，乙')
        state = load_latest_gsxt_batch()
        self.assertEqual(state.phase, 'paused')
        self.assertEqual(state.pending_indices, [2])
        self.assertTrue((state.output_dir / '001_甲.png').exists())

    async def test_export_failure_can_be_repaired_without_browser_or_requery(self):
        with patch.object(runner, 'search_single_company', side_effect=lambda **kw: self.result(kw)), patch.object(
            runner, 'write_records_to_excel', side_effect=PermissionError('file busy'),
        ):
            result = await runner.run_gsxt_penalty_batch_with_page(self.page, '甲')
        self.assertIn('Excel 导出失败', result[3])
        self.assertIsNone(result[0])
        state = load_latest_gsxt_batch()
        with patch.object(runner, 'search_single_company') as search:
            result = await runner.run_gsxt_penalty_batch_with_page(None, '甲', batch_state=state)
        search.assert_not_called()
        self.assertTrue(Path(result[1]).exists())

    async def test_manual_subject_review_remains_terminal_and_is_not_guessed_or_retried(self):
        with patch.object(runner, 'search_single_company', side_effect=lambda **kw: self.result(
            kw, CheckStatus.PENDING_MANUAL_REVIEW, issues=['ENTITY_AMBIGUOUS'],
        )):
            await runner.run_gsxt_penalty_batch_with_page(self.page, '甲')
        state = load_latest_gsxt_batch()
        self.assertEqual(state.pending_indices, [])
        self.assertEqual(state.entries[1].record.result_status, CheckStatus.PENDING_MANUAL_REVIEW)

    async def test_different_list_does_not_modify_checkpoint(self):
        state = GsxtBatchState(self.root / 'batch', ['甲', '乙'], runner.GSXT_URL)
        state.save()
        original = (state.output_dir / CHECKPOINT_NAME).read_bytes()
        with patch.object(runner, 'search_single_company') as search:
            result = await runner.run_gsxt_penalty_batch_with_page(self.page, '丙', batch_state=state)
        search.assert_not_called()
        self.assertIn('清单与原批次不同', result[3])
        self.assertEqual((state.output_dir / CHECKPOINT_NAME).read_bytes(), original)

    async def test_duplicate_names_keep_separate_original_indices(self):
        with patch.object(runner, 'search_single_company', side_effect=lambda **kw: self.result(kw)):
            await runner.run_gsxt_penalty_batch_with_page(self.page, '甲，甲')
        state = load_latest_gsxt_batch()
        self.assertEqual(sorted(state.entries), [1, 2])
        self.assertEqual(state.company_names, ['甲', '甲'])

    def test_atomic_save_failure_keeps_previous_checkpoint(self):
        state = GsxtBatchState(self.root / 'batch', ['甲'], runner.GSXT_URL)
        state.save()
        path = state.output_dir / CHECKPOINT_NAME
        previous = path.read_bytes()
        state.phase = 'running'
        with patch.object(Path, 'replace', side_effect=OSError('disk error')):
            with self.assertRaises(OSError):
                state.save()
        self.assertEqual(path.read_bytes(), previous)
        self.assertEqual(GsxtBatchState.load(path).phase, 'paused')

    def test_latest_completed_batch_does_not_resume_older_unfinished_batch(self):
        old = GsxtBatchState(self.root / '20260101' / runner.GSXT_OUTPUT_NAME, ['旧公司'], runner.GSXT_URL)
        new = GsxtBatchState(self.root / '20260102' / runner.GSXT_OUTPUT_NAME, ['新公司'], runner.GSXT_URL)
        old.save()
        new.phase = 'completed'
        new.record_result(*self.result(dict(index=1, company_name='新公司', output_dir=old.output_dir, total=1)))
        new.save()
        self.assertEqual(load_latest_gsxt_batch().company_names, ['新公司'])
        self.assertEqual(load_latest_gsxt_batch().pending_indices, [])

    def test_corrupt_checkpoint_is_not_silently_ignored(self):
        state = GsxtBatchState(self.root / '20260101' / runner.GSXT_OUTPUT_NAME, ['甲'], runner.GSXT_URL)
        state.save()
        (state.output_dir / CHECKPOINT_NAME).write_text('{broken')
        with self.assertRaises(json.JSONDecodeError):
            load_latest_gsxt_batch()


class GsxtResumeAppTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # 执行业务回调原代码，避免导入整个 Gradio UI 或启动真实浏览器。
        source = (Path(__file__).resolve().parents[1] / 'app.py').read_text()
        tree = ast.parse(source)
        nodes = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == '_run_gsxt_penalties']
        self.state = GsxtBatchState(Path('/unused'), ['甲', '乙'], runner.GSXT_URL)
        self.ns = {
            'asyncio': asyncio, 'parse_keywords': parse_keywords,
            'GsxtHomeState': GsxtHomeState,
            '_gsxt_run_lock': None, '_gsxt_page_ready': True,
            '_gsxt_login_confirmed': False,
            '_gsxt_page': SimpleNamespace(is_closed=lambda: False),
            '_gsxt_context': object(),
            '_gsxt_browser': SimpleNamespace(is_connected=lambda: True),
            '_gsxt_diagnostic_session': None, '_gsxt_diagnostic_file': None,
            'load_latest_gsxt_batch': Mock(return_value=self.state),
            'open_gsxt_browser': AsyncMock(return_value=('ready', None)),
            'attach_gsxt_user_page': AsyncMock(return_value=('ready', None)),
            'check_current_gsxt_home': AsyncMock(return_value=(SimpleNamespace(is_ready=True), None, None)),
            'run_gsxt_penalty_batch_with_page': AsyncMock(return_value=(None, None, None, 'done')),
            'export_gsxt_batch': Mock(return_value=(None, None, None, 'exported')),
            'to_gradio_file': lambda value: value,
        }
        exec(compile(ast.Module(body=nodes, type_ignores=[]), 'app.py', 'exec'), self.ns)

    async def invoke(self, names='', resume=True):
        return await self.ns['_run_gsxt_penalties'](names, resume=resume, progress=Mock())

    async def test_resume_adopts_recovered_home_and_uses_saved_list_without_new_confirmation(self):
        result = await self.invoke()
        self.assertEqual(result[3], 'done')
        self.ns['attach_gsxt_user_page'].assert_awaited_once()
        call = self.ns['run_gsxt_penalty_batch_with_page'].call_args
        self.assertEqual(call.args[1], '甲\n乙')
        self.assertIs(call.kwargs['batch_state'], self.state)
        self.assertFalse(self.ns['_gsxt_run_lock'].locked())

    async def test_busy_task_does_not_touch_page_or_schedule_another_batch(self):
        lock = asyncio.Lock()
        await lock.acquire()
        self.ns['_gsxt_run_lock'] = lock
        result = await self.invoke()
        self.assertIn('正在运行', result[3])
        self.ns['attach_gsxt_user_page'].assert_not_awaited()
        self.ns['run_gsxt_penalty_batch_with_page'].assert_not_awaited()
        lock.release()

    async def test_unhealthy_home_preserves_state_and_does_not_query(self):
        self.ns['check_current_gsxt_home'].return_value = (SimpleNamespace(is_ready=False, state=GsxtHomeState.LOGIN_REQUIRED), None, None)
        result = await self.invoke()
        self.assertIn('LOGIN_REQUIRED', result[3])
        self.ns['run_gsxt_penalty_batch_with_page'].assert_not_awaited()
        self.assertEqual(self.state.pending_indices, [1, 2])

    async def test_no_checkpoint_and_changed_input_are_safe(self):
        result = await self.invoke('新企业')
        self.assertIn('清单与最近', result[3])
        self.ns['load_latest_gsxt_batch'].return_value = None
        result = await self.invoke()
        self.assertIn('没有可继续', result[3])
        self.ns['attach_gsxt_user_page'].assert_not_awaited()

    async def test_unexpected_runner_error_releases_lock_and_tells_user_to_continue(self):
        self.ns['run_gsxt_penalty_batch_with_page'].side_effect = RuntimeError('connection lost')
        result = await self.invoke()
        self.assertIn('点击「继续」', result[3])
        self.assertFalse(self.ns['_gsxt_run_lock'].locked())

    async def test_new_batch_still_requires_login_confirmation(self):
        result = await self.invoke('甲', resume=False)
        self.assertIn('我已登录', result[3])
        self.ns['run_gsxt_penalty_batch_with_page'].assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
