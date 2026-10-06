import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from runners.common.result_model import CheckStatus
from runners.enterprise import gsxt_runner
from runners.enterprise.gsxt_runner import (
    GsxtManualVerificationError,
    GsxtPageStructureError,
    SubjectCandidate,
    _click_subject_candidate,
    _open_required_detail_sections,
    _open_penalty_section,
    classify_gsxt_failure,
    classify_penalty_state,
    classify_gsxt_query_gate,
    normalize_control_label,
    normalize_subject_name,
    prepare_gsxt_home,
    resolve_subject_candidate,
    wait_for_gsxt_subject_candidates,
)
from runners.enterprise.gsxt_home_health import (
    GsxtEnvironmentCheckFailedError,
    GsxtHomeHealth,
    GsxtHomeLoginRequiredError,
    GsxtHomeState,
    GsxtPageNotReadyError,
)


def home_health(state: GsxtHomeState) -> GsxtHomeHealth:
    return GsxtHomeHealth(
        state=state,
        final_url="https://www.gsxt.gov.cn/index.html",
        title=(
            "Environment Checking"
            if state is GsxtHomeState.ENVIRONMENT_CHECK_FAILED
            else "国家企业信用信息公示系统"
        ),
        ready_state="complete",
        body_text_length=0,
        body_html_length=0,
        body_html_snippet="",
        search_input_count=0,
        visible_search_input_count=0,
        query_control_count=0,
        visible_query_control_count=0,
        main_document_status=412,
        issues=(state.value,),
        detail=state.value,
    )


class GsxtSubjectResolutionTests(unittest.TestCase):
    def test_normalizes_full_width_and_whitespace(self):
        self.assertEqual(normalize_subject_name("Ａ 公司\n"), "A公司")

    def test_unique_exact_name_and_code_is_selected(self):
        candidate, issues, _ = resolve_subject_candidate(
            "甲公司",
            [{"name": "甲公司", "credit_code": "91350100M000100Y43"}],
        )
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.credit_code, "91350100M000100Y43")
        self.assertEqual(issues, ())

    def test_multiple_exact_subjects_are_ambiguous(self):
        candidate, issues, _ = resolve_subject_candidate(
            "甲公司",
            [
                {"name": "甲公司", "credit_code": "91350100M000100Y43"},
                {"name": "甲公司", "credit_code": "91350100M000100Y44"},
            ],
        )
        self.assertIsNone(candidate)
        self.assertIn("ENTITY_AMBIGUOUS", issues)

    def test_exact_name_is_selected_over_branch_name(self):
        candidate, issues, _ = resolve_subject_candidate(
            "甲公司",
            [
                {
                    "name": "甲公司",
                    "credit_code": "91350100M000100Y43",
                    "href": "https://example.test/exact",
                },
                {
                    "name": "甲公司望海路分公司",
                    "credit_code": "91350100M000100Y44",
                    "href": "https://example.test/branch",
                },
            ],
        )
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.credit_code, "91350100M000100Y43")
        self.assertEqual(candidate.href, "https://example.test/exact")
        self.assertEqual(issues, ())

    def test_duplicate_dom_candidates_are_one_logical_subject(self):
        candidate, issues, _ = resolve_subject_candidate(
            "甲公司",
            [
                {
                    "name": "甲公司",
                    "credit_code": "91350100M000100Y43",
                    "href": "https://example.test/detail",
                },
                {
                    "name": "甲公司",
                    "credit_code": "91350100M000100Y43",
                    "href": "https://example.test/detail",
                },
            ],
        )
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.href, "https://example.test/detail")
        self.assertEqual(issues, ())

    def test_similar_name_is_never_auto_selected(self):
        candidate, issues, _ = resolve_subject_candidate(
            "甲公司",
            [{"name": "甲公司分公司", "credit_code": "91350100M000100Y43"}],
        )
        self.assertIsNone(candidate)
        self.assertIn("ENTITY_NOT_FOUND_OR_NOT_EXACT", issues)

    def test_query_button_nbsp_is_normalized(self):
        self.assertEqual(
            normalize_control_label("查\u00a0\u00a0\u00a0\u00a0询\n"),
            "查询",
        )


class GsxtSubjectClickTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_dom_links_for_one_subject_are_clickable(self):
        page = type("Page", (), {})()
        page.url = 'https://example.test/results'
        async def navigate(**kwargs):
            page.url = 'https://example.test/detail'
        control = Mock(click=AsyncMock(side_effect=navigate))
        page.locator = Mock(return_value=control)
        page.context = type("Context", (), {"pages": [page]})()
        page.evaluate = AsyncMock(return_value={
            "clicked": True,
            "logical_count": 1,
            "dom_count": 3,
        })
        page.wait_for_timeout = AsyncMock()
        page.wait_for_load_state = AsyncMock()
        page.bring_to_front = AsyncMock()
        candidate = SubjectCandidate(
            name="甲公司",
            credit_code="91350100M000100Y43",
            href="https://example.test/detail",
        )

        detail_page = await _click_subject_candidate(page, candidate)

        self.assertIs(detail_page, page)
        control.click.assert_awaited_once_with(timeout=15_000)
        page.wait_for_load_state.assert_awaited_once_with(
            "domcontentloaded",
            timeout=60_000,
        )
        payload = page.evaluate.await_args.args[1]
        self.assertEqual(payload["expectedHref"], candidate.href)

    async def test_multiple_logical_links_are_not_clicked(self):
        page = type("Page", (), {})()
        page.url = 'https://example.test/results'
        page.context = type("Context", (), {"pages": [page]})()
        page.evaluate = AsyncMock(return_value={
            "clicked": False,
            "logical_count": 2,
            "dom_count": 3,
        })
        candidate = SubjectCandidate(
            name="甲公司",
            credit_code="91350100M000100Y43",
        )

        with self.assertRaises(GsxtPageStructureError):
            await _click_subject_candidate(page, candidate)


class GsxtHomeReturnTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_to_adopted_authenticated_home(self):
        page = type("Page", (), {})()
        page.bring_to_front = AsyncMock()
        page.goto = AsyncMock(
            return_value=type("Response", (), {"status": 200})()
        )
        page.wait_for_timeout = AsyncMock()
        home_url = "https://shiming.gsxt.gov.cn/index.html"

        with patch(
            "runners.enterprise.gsxt_runner.validate_gsxt_home",
            new=AsyncMock(),
        ) as validate:
            await prepare_gsxt_home(page, home_url)

        page.goto.assert_awaited_once_with(
            home_url,
            wait_until="domcontentloaded",
            timeout=60_000,
        )
        validate.assert_awaited_once_with(page)


class GsxtManualVerificationTests(unittest.IsolatedAsyncioTestCase):
    def test_captcha_has_priority_over_login_marker(self):
        self.assertEqual(
            classify_gsxt_query_gate({
                "captcha_required": True,
                "login_required": True,
            }),
            "CAPTCHA_REQUIRED",
        )

    async def test_captcha_disappearance_automatically_resumes_query(self):
        page = type("Page", (), {})()
        page.wait_for_timeout = AsyncMock()
        candidate = {
            "name": "甲公司",
            "credit_code": "91350100M000100Y43",
            "text": "甲公司 91350100M000100Y43",
        }
        gates = [
            {"captcha_required": True, "login_required": False},
            {"captcha_required": False, "login_required": False},
            {"captcha_required": False, "login_required": False},
            {"captcha_required": False, "login_required": False},
        ]
        with (
            patch(
                "runners.enterprise.gsxt_runner._detect_environment_check",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "runners.enterprise.gsxt_runner.inspect_gsxt_query_gate",
                new=AsyncMock(side_effect=gates),
            ),
            patch(
                "runners.enterprise.gsxt_runner._inspect_subject_candidates",
                new=AsyncMock(return_value=[candidate]),
            ),
        ):
            candidates, captcha_seen = await wait_for_gsxt_subject_candidates(
                page,
                "甲公司",
                1,
                1,
            )

        self.assertTrue(captcha_seen)
        self.assertEqual(candidates, [candidate])

    async def test_unfinished_captcha_times_out_before_subject_parsing(self):
        page = type("Page", (), {})()
        page.wait_for_timeout = AsyncMock()
        subject_inspector = AsyncMock(return_value=[])
        with (
            patch(
                "runners.enterprise.gsxt_runner._detect_environment_check",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "runners.enterprise.gsxt_runner.inspect_gsxt_query_gate",
                new=AsyncMock(return_value={
                    "captcha_required": True,
                    "login_required": False,
                }),
            ),
            patch(
                "runners.enterprise.gsxt_runner._inspect_subject_candidates",
                new=subject_inspector,
            ),
            patch(
                "runners.enterprise.gsxt_runner.CAPTCHA_WAIT_TIMEOUT_MS",
                500,
            ),
        ):
            with self.assertRaises(GsxtManualVerificationError) as raised:
                await wait_for_gsxt_subject_candidates(
                    page,
                    "甲公司",
                    1,
                    3,
                )

        self.assertEqual(raised.exception.issue, "CAPTCHA_MANUAL_TIMEOUT")
        subject_inspector.assert_not_awaited()

    async def test_navigation_during_captcha_release_is_retried(self):
        page = type("Page", (), {})()
        page.wait_for_timeout = AsyncMock()
        candidate = {
            "name": "甲公司",
            "credit_code": "91350100M000100Y43",
            "text": "甲公司 91350100M000100Y43",
        }
        gates = [
            {"captcha_required": True, "login_required": False},
            RuntimeError("Execution context was destroyed due to navigation"),
            {"captcha_required": False, "login_required": False},
            {"captcha_required": False, "login_required": False},
            {"captcha_required": False, "login_required": False},
        ]
        with (
            patch(
                "runners.enterprise.gsxt_runner._detect_environment_check",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "runners.enterprise.gsxt_runner.inspect_gsxt_query_gate",
                new=AsyncMock(side_effect=gates),
            ),
            patch(
                "runners.enterprise.gsxt_runner._inspect_subject_candidates",
                new=AsyncMock(return_value=[candidate]),
            ),
        ):
            candidates, captcha_seen = await wait_for_gsxt_subject_candidates(
                page,
                "甲公司",
                1,
                1,
            )

        self.assertTrue(captcha_seen)
        self.assertEqual(candidates, [candidate])


class GsxtPenaltyEntryTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_controls_for_same_target_are_accepted(self):
        page = type("Page", (), {})()
        page.evaluate = AsyncMock(return_value={
            "clicked": True,
            "logical_count": 1,
            "dom_count": 2,
            "target": "wrap-ncase",
        })
        page.wait_for_timeout = AsyncMock()

        await _open_penalty_section(page)

        page.wait_for_timeout.assert_awaited_once_with(1_500)
        self.assertEqual(
            page.evaluate.await_args.args[1],
            "行政处罚信息",
        )

    async def test_different_penalty_targets_remain_ambiguous(self):
        page = type("Page", (), {})()
        page.evaluate = AsyncMock(return_value={
            "clicked": False,
            "logical_count": 2,
            "dom_count": 2,
            "target": "",
        })

        with self.assertRaises(GsxtPageStructureError):
            await _open_penalty_section(page)

    async def test_opens_three_required_detail_sections_in_order(self):
        page = type("Page", (), {})()
        page.evaluate = AsyncMock(side_effect=[
            {
                "clicked": True,
                "logical_count": 1,
                "dom_count": 1,
                "target": "wrap-ncase",
            },
            {
                "clicked": True,
                "logical_count": 1,
                "dom_count": 1,
                "target": "wrap-abnormal",
            },
            {
                "clicked": True,
                "logical_count": 1,
                "dom_count": 1,
                "target": "wrap-serious-illegal",
            },
        ])
        page.wait_for_timeout = AsyncMock()

        await _open_required_detail_sections(page)

        self.assertEqual(
            [call.args[1] for call in page.evaluate.await_args_list],
            [
                "行政处罚信息",
                "列入经营异常名录信息",
                "列入严重违法失信名单（黑名单）信息",
            ],
        )
        self.assertEqual(page.wait_for_timeout.await_count, 3)
        page.wait_for_timeout.assert_awaited_with(1_500)

    async def test_required_sections_stop_on_ambiguous_entry(self):
        page = type("Page", (), {})()
        page.evaluate = AsyncMock(side_effect=[
            {
                "clicked": True,
                "logical_count": 1,
                "dom_count": 1,
                "target": "wrap-ncase",
            },
            {
                "clicked": False,
                "logical_count": 2,
                "dom_count": 2,
                "target": "",
            },
        ])
        page.wait_for_timeout = AsyncMock()

        with self.assertRaisesRegex(
            GsxtPageStructureError,
            "列入经营异常名录信息",
        ):
            await _open_required_detail_sections(page)

        self.assertEqual(
            [call.args[1] for call in page.evaluate.await_args_list],
            ["行政处罚信息", "列入经营异常名录信息"],
        )
        page.wait_for_timeout.assert_awaited_once_with(1_500)


class GsxtEvidenceScreenshotTests(unittest.IsolatedAsyncioTestCase):
    """每家企业只保存带证据头的整页截图；多页处罚逐页各存一张整页截图。"""

    async def run_company(self, first_outcome, page_outcomes=()):
        detail_page = SimpleNamespace(
            url="https://shiming.gsxt.gov.cn/detail",
            title=AsyncMock(return_value="国家企业信用信息公示系统"),
        )
        candidate = SubjectCandidate("甲公司", "91350100M000100Y43")
        states = [({"signature": "first"}, first_outcome)] + [
            ({"signature": f"page-{number}"}, outcome)
            for number, outcome in enumerate(page_outcomes, start=1)
        ]
        with tempfile.TemporaryDirectory() as directory, patch.multiple(
            gsxt_runner,
            prepare_gsxt_home=AsyncMock(),
            _detect_login_or_verification=AsyncMock(return_value=False),
            _find_home_search_input=AsyncMock(
                return_value=SimpleNamespace(fill=AsyncMock())
            ),
            _find_search_control_near_input=AsyncMock(
                return_value=SimpleNamespace(click=AsyncMock())
            ),
            wait_for_gsxt_subject_candidates=AsyncMock(
                return_value=([candidate], False)
            ),
            resolve_subject_candidate=Mock(return_value=(candidate, (), "")),
            _click_subject_candidate=AsyncMock(return_value=detail_page),
            _verify_detail_subject=AsyncMock(),
            _open_required_detail_sections=AsyncMock(),
            wait_for_stable_penalty_state=AsyncMock(side_effect=states),
            _capture_full_detail=AsyncMock(),
            _capture_with_header=AsyncMock(),
            _go_to_next_penalty_page=AsyncMock(),
        ):
            record, _, _, stop = await gsxt_runner.search_single_company(
                page=SimpleNamespace(),
                company_name="甲公司",
                index=1,
                total=1,
                output_dir=Path(directory),
                home_url=gsxt_runner.GSXT_URL,
            )
            full_page_paths = [
                call.args[1]
                for call in gsxt_runner._capture_full_detail.await_args_list
            ] + [
                call.args[1]
                for call in gsxt_runner._capture_with_header.await_args_list
            ]
            self.page_turns = gsxt_runner._go_to_next_penalty_page.await_count
        return record, stop, [path.name for path in full_page_paths]

    async def test_no_hit_saves_only_one_full_page_screenshot(self):
        record, stop, shots = await self.run_company(
            gsxt_runner.PenaltyOutcome(CheckStatus.NO_HIT, 0, 0)
        )
        self.assertFalse(stop)
        self.assertEqual(record.result_status, CheckStatus.NO_HIT)
        self.assertEqual(shots, ["001_甲公司_国家企业信用信息公示系统.png"])
        self.assertEqual(record.evidence_files, shots)
        self.assertNotIn("电脑时间现场截图", record.extra_fields)

    async def test_multi_page_hit_saves_a_full_page_per_page(self):
        hit = gsxt_runner.PenaltyOutcome(CheckStatus.HIT, 12, 2)
        record, _, shots = await self.run_company(hit, [hit, hit])
        self.assertEqual(record.result_status, CheckStatus.HIT)
        self.assertEqual(
            shots,
            [
                "001_甲公司_国家企业信用信息公示系统.png",
                "001_甲公司_国家企业信用信息公示系统_行政处罚_第002页_共002页.png",
            ],
        )
        self.assertEqual(record.extra_fields["实际保存页数"], 2)
        self.assertEqual(self.page_turns, 1)


class GsxtPenaltyClassifierTests(unittest.TestCase):
    def test_explicit_zero_is_no_hit(self):
        outcome = classify_penalty_state({
            "structure_ok": True,
            "login_required": False,
            "result_count": 0,
            "row_count": 0,
            "total_pages": 0,
            "explicit_no_hit": True,
        })
        self.assertEqual(outcome.status, CheckStatus.NO_HIT)

    def test_missing_structure_is_query_failed(self):
        outcome = classify_penalty_state({"structure_ok": False})
        self.assertEqual(outcome.status, CheckStatus.QUERY_FAILED)

    def test_login_is_pending_even_if_structure_is_missing(self):
        outcome = classify_penalty_state({
            "login_required": True,
            "structure_ok": False,
        })
        self.assertEqual(outcome.status, CheckStatus.PENDING_MANUAL_REVIEW)

    def test_positive_records_require_known_pagination(self):
        outcome = classify_penalty_state({
            "structure_ok": True,
            "login_required": False,
            "result_count": 2,
            "row_count": 2,
            "total_pages": None,
        })
        self.assertEqual(outcome.status, CheckStatus.PENDING_MANUAL_REVIEW)
        self.assertIn("PAGINATION_UNCERTAIN", outcome.issues)

    def test_positive_records_with_pages_are_hit(self):
        outcome = classify_penalty_state({
            "structure_ok": True,
            "login_required": False,
            "result_count": 11,
            "row_count": 10,
            "total_pages": 2,
        })
        self.assertEqual(outcome.status, CheckStatus.HIT)
        self.assertEqual(outcome.total_pages, 2)


class GsxtFailureClassifierTests(unittest.TestCase):
    def test_unfinished_captcha_is_pending_and_stops_batch(self):
        status, issue, stop_batch = classify_gsxt_failure(
            GsxtManualVerificationError(
                "CAPTCHA_MANUAL_TIMEOUT",
                "人工验证码未在限定时间内完成。",
            )
        )
        self.assertEqual(status, CheckStatus.PENDING_MANUAL_REVIEW)
        self.assertEqual(issue, "CAPTCHA_MANUAL_TIMEOUT")
        self.assertTrue(stop_batch)

    def test_environment_check_never_maps_to_no_hit_or_login(self):
        status, issue, stop_batch = classify_gsxt_failure(
            GsxtEnvironmentCheckFailedError(
                home_health(GsxtHomeState.ENVIRONMENT_CHECK_FAILED)
            )
        )
        self.assertEqual(status, CheckStatus.PENDING_MANUAL_REVIEW)
        self.assertEqual(issue, "ENVIRONMENT_CHECK_FAILED")
        self.assertTrue(stop_batch)
        self.assertNotEqual(status, CheckStatus.NO_HIT)
        self.assertNotEqual(issue, "LOGIN_REQUIRED")

    def test_blank_home_maps_to_query_failed(self):
        status, issue, stop_batch = classify_gsxt_failure(
            GsxtPageNotReadyError(
                home_health(GsxtHomeState.PAGE_NOT_READY)
            )
        )
        self.assertEqual(status, CheckStatus.QUERY_FAILED)
        self.assertEqual(issue, "PAGE_NOT_READY")
        self.assertTrue(stop_batch)

    def test_real_login_remains_manual_review(self):
        status, issue, stop_batch = classify_gsxt_failure(
            GsxtHomeLoginRequiredError(
                home_health(GsxtHomeState.LOGIN_REQUIRED)
            )
        )
        self.assertEqual(status, CheckStatus.PENDING_MANUAL_REVIEW)
        self.assertEqual(issue, "LOGIN_REQUIRED")
        self.assertTrue(stop_batch)


if __name__ == "__main__":
    unittest.main()
