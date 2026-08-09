import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from runners.enterprise.gsxt_home_health import (
    GsxtEnvironmentCheckFailedError,
    GsxtHomeDiagnosticSession,
    GsxtHomeHealth,
    GsxtHomeState,
    GsxtUserPageSelectionError,
    adopt_user_gsxt_home_page,
    classify_gsxt_home_snapshot,
    is_gsxt_query_home_url,
    is_verified_bing_gsxt_result,
    open_gsxt_home_with_recovery,
    select_user_gsxt_home_page,
    validate_gsxt_home,
)


def ready_snapshot(**overrides):
    payload = {
        "final_url": "https://www.gsxt.gov.cn/index.html",
        "title": "国家企业信用信息公示系统",
        "ready_state": "complete",
        "body_text": "国家企业信用信息公示系统 企业信用信息查询 " * 3,
        "body_html": "<main><input><button>查询</button></main>" * 3,
        "search_input_count": 1,
        "visible_search_input_count": 1,
        "query_control_count": 1,
        "visible_query_control_count": 1,
        "environment_check": False,
        "login_required": False,
    }
    payload.update(overrides)
    return payload


def health(state: GsxtHomeState) -> GsxtHomeHealth:
    return GsxtHomeHealth(
        state=state,
        final_url="https://www.gsxt.gov.cn/index.html",
        title="Environment Checking" if state is not GsxtHomeState.READY else "GSXT",
        ready_state="complete",
        body_text_length=0 if state is not GsxtHomeState.READY else 100,
        body_html_length=0 if state is not GsxtHomeState.READY else 100,
        body_html_snippet="",
        search_input_count=0 if state is not GsxtHomeState.READY else 1,
        visible_search_input_count=0 if state is not GsxtHomeState.READY else 1,
        query_control_count=0 if state is not GsxtHomeState.READY else 1,
        visible_query_control_count=0 if state is not GsxtHomeState.READY else 1,
        main_document_status=None,
        issues=(state.value,),
        detail=state.value,
    )


class GsxtHomeClassifierTests(unittest.TestCase):
    def test_bing_entry_only_accepts_matching_official_direct_link(self):
        self.assertTrue(
            is_verified_bing_gsxt_result(
                "国家企业信用信息公示系统",
                "https://www.gsxt.gov.cn/index.html",
            )
        )
        self.assertFalse(
            is_verified_bing_gsxt_result(
                "国家企业信用信息公示系统",
                "https://example.com/fake",
            )
        )
        self.assertFalse(
            is_verified_bing_gsxt_result(
                "其他网站",
                "https://www.gsxt.gov.cn/index.html",
            )
        )

    def test_ready_requires_visible_input_and_query_control(self):
        result = classify_gsxt_home_snapshot(ready_snapshot())
        self.assertEqual(result.state, GsxtHomeState.READY)

    def test_authenticated_shiming_home_can_be_ready(self):
        result = classify_gsxt_home_snapshot(
            ready_snapshot(
                final_url="https://shiming.gsxt.gov.cn/index.html"
            )
        )
        self.assertEqual(result.state, GsxtHomeState.READY)

    def test_environment_check_is_not_login_required(self):
        result = classify_gsxt_home_snapshot(
            ready_snapshot(
                title="Environment Checking",
                body_text="",
                body_html="",
                visible_search_input_count=0,
                visible_query_control_count=0,
                login_required=True,
            )
        )
        self.assertEqual(
            result.state,
            GsxtHomeState.ENVIRONMENT_CHECK_FAILED,
        )
        self.assertNotEqual(result.state, GsxtHomeState.LOGIN_REQUIRED)

    def test_blank_page_is_page_not_ready(self):
        result = classify_gsxt_home_snapshot(
            ready_snapshot(
                title="",
                body_text=" ",
                body_html=" ",
                visible_search_input_count=0,
                visible_query_control_count=0,
            )
        )
        self.assertEqual(result.state, GsxtHomeState.PAGE_NOT_READY)
        self.assertIn("BODY_TEXT_ALMOST_EMPTY", result.issues)

    def test_main_document_4xx_is_page_not_ready(self):
        result = classify_gsxt_home_snapshot(
            ready_snapshot(),
            main_document_status=412,
        )
        self.assertEqual(result.state, GsxtHomeState.PAGE_NOT_READY)
        self.assertIn("MAIN_DOCUMENT_HTTP_412", result.issues)

    def test_missing_query_control_is_page_not_ready(self):
        result = classify_gsxt_home_snapshot(
            ready_snapshot(
                query_control_count=0,
                visible_query_control_count=0,
            )
        )
        self.assertEqual(result.state, GsxtHomeState.PAGE_NOT_READY)
        self.assertIn("HOME_QUERY_CONTROL_NOT_READY", result.issues)

    def test_failed_script_is_critical_resource_failure(self):
        result = classify_gsxt_home_snapshot(
            ready_snapshot(),
            diagnostic_events=[{
                "event": "requestfailed",
                "resource_type": "script",
                "url": "https://www.gsxt.gov.cn/app.js",
            }],
        )
        self.assertEqual(result.state, GsxtHomeState.PAGE_NOT_READY)
        self.assertIn("CRITICAL_RESOURCE_FAILED", result.issues)

    def test_failed_third_party_script_does_not_poison_ready_home(self):
        result = classify_gsxt_home_snapshot(
            ready_snapshot(),
            diagnostic_events=[{
                "event": "requestfailed",
                "resource_type": "script",
                "url": "https://analytics.example.com/optional.js",
            }],
        )
        self.assertEqual(result.state, GsxtHomeState.READY)
        self.assertNotIn("CRITICAL_RESOURCE_FAILED", result.issues)

    def test_real_login_page_has_separate_state(self):
        result = classify_gsxt_home_snapshot(
            ready_snapshot(
                title="用户登录",
                body_text="请登录后继续访问国家企业信用信息公示系统 " * 3,
                body_html=(
                    "<main>请登录后继续访问国家企业信用信息公示系统</main>" * 3
                ),
                search_input_count=0,
                visible_search_input_count=0,
                query_control_count=0,
                visible_query_control_count=0,
                login_required=True,
            )
        )
        self.assertEqual(result.state, GsxtHomeState.LOGIN_REQUIRED)


class GsxtHomeValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_environment_check_raises_environment_error(self):
        page = object()
        snapshot = ready_snapshot(
            title="Environment Checking",
            body_text="",
            body_html="",
            visible_search_input_count=0,
            visible_query_control_count=0,
        )
        with patch(
            "runners.enterprise.gsxt_home_health.inspect_gsxt_home_dom",
            new=AsyncMock(return_value=snapshot),
        ):
            with self.assertRaises(GsxtEnvironmentCheckFailedError):
                await validate_gsxt_home(page)


class FakePage:
    def __init__(self):
        self.handlers = {}
        self.url = "https://www.gsxt.gov.cn/index.html"
        self.wait_for_timeout = AsyncMock()

    def on(self, name, handler):
        self.handlers[name] = handler

    def remove_listener(self, name, handler):
        if self.handlers.get(name) is handler:
            self.handlers.pop(name)


class SelectablePage(FakePage):
    def __init__(self, url: str, visibility: str = "hidden"):
        super().__init__()
        self.url = url
        self.evaluate = AsyncMock(return_value=visibility)
        self.goto = AsyncMock()
        self.reload = AsyncMock()

    def is_closed(self):
        return False


class FakeDiagnosticSession:
    def __init__(self):
        self.capture = AsyncMock(
            return_value=health(GsxtHomeState.PAGE_NOT_READY)
        )
        self.attached = []
        self.events = []

    def attach(self, page):
        self.attached.append(page)

    def start_event_window(self):
        return 0

    def _append_event(self, event, **fields):
        self.events.append({"event": event, **fields})

    def archive(self):
        return Path("/tmp/gsxt-diagnostic.zip")


class GsxtUserPageAdoptionTests(unittest.IsolatedAsyncioTestCase):
    def test_public_and_authenticated_query_domains_are_eligible(self):
        self.assertTrue(
            is_gsxt_query_home_url(
                "https://www.gsxt.gov.cn/index.html"
            )
        )
        self.assertTrue(
            is_gsxt_query_home_url(
                "https://shiming.gsxt.gov.cn/index.html"
            )
        )
        self.assertFalse(
            is_gsxt_query_home_url(
                "https://login.gsxt.gov.cn/index.html"
            )
        )

    async def test_selects_unique_visible_public_page(self):
        background = SelectablePage(
            "https://www.gsxt.gov.cn/index.html", "hidden"
        )
        foreground = SelectablePage(
            "https://www.gsxt.gov.cn/index.html", "visible"
        )
        context = type(
            "Context",
            (),
            {"pages": [background, foreground]},
        )()

        selected = await select_user_gsxt_home_page(context)

        self.assertIs(selected, foreground)

    async def test_selects_authenticated_query_home(self):
        authenticated_home = SelectablePage(
            "https://shiming.gsxt.gov.cn/index.html", "visible"
        )
        context = type(
            "Context",
            (),
            {"pages": [authenticated_home]},
        )()

        selected = await select_user_gsxt_home_page(context)

        self.assertIs(selected, authenticated_home)

    async def test_multiple_background_pages_are_ambiguous(self):
        first = SelectablePage(
            "https://www.gsxt.gov.cn/index.html", "hidden"
        )
        second = SelectablePage(
            "https://www.gsxt.gov.cn/index.html?tab=2", "hidden"
        )
        context = type("Context", (), {"pages": [first, second]})()

        with self.assertRaises(GsxtUserPageSelectionError):
            await select_user_gsxt_home_page(context)

    async def test_adoption_never_navigates_or_reloads(self):
        page = SelectablePage(
            "https://www.gsxt.gov.cn/index.html", "visible"
        )
        context = type("Context", (), {"pages": [page]})()
        session = FakeDiagnosticSession()
        session.capture.return_value = health(GsxtHomeState.READY)

        result = await adopt_user_gsxt_home_page(context, session)

        self.assertIs(result.page, page)
        self.assertTrue(result.health.is_ready)
        page.goto.assert_not_awaited()
        page.reload.assert_not_awaited()
        self.assertEqual(session.events[0]["event"], "user_page_adopted")


class GsxtHomeRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_recovery_attempts_are_strictly_bounded(self):
        first_page = FakePage()
        second_page = FakePage()
        context = type("Context", (), {})()
        context.new_page = AsyncMock(return_value=second_page)
        fake_session = FakeDiagnosticSession()
        enter_via_bing = AsyncMock(
            side_effect=[
                (first_page, health(GsxtHomeState.PAGE_NOT_READY)),
                (second_page, health(GsxtHomeState.PAGE_NOT_READY)),
            ]
        )
        navigate = AsyncMock(
            return_value=health(GsxtHomeState.PAGE_NOT_READY)
        )

        with (
            patch(
                "runners.enterprise.gsxt_home_health.GsxtHomeDiagnosticSession",
                return_value=fake_session,
            ),
            patch(
                "runners.enterprise.gsxt_home_health._navigate_and_capture",
                new=navigate,
            ),
            patch(
                "runners.enterprise.gsxt_home_health."
                "_enter_gsxt_via_bing_and_capture",
                new=enter_via_bing,
            ),
        ):
            result = await open_gsxt_home_with_recovery(
                context,
                first_page,
            )

        self.assertEqual(enter_via_bing.await_count, 2)
        self.assertEqual(navigate.await_count, 1)
        self.assertEqual(fake_session.capture.await_count, 1)
        context.new_page.assert_awaited_once()
        self.assertTrue(navigate.await_args.kwargs["reload_page"])
        self.assertIs(result.page, second_page)

    async def test_login_required_is_handed_to_user_without_reload_loop(self):
        page = FakePage()
        context = type("Context", (), {})()
        context.new_page = AsyncMock()
        fake_session = FakeDiagnosticSession()
        enter_via_bing = AsyncMock(
            return_value=(page, health(GsxtHomeState.LOGIN_REQUIRED))
        )
        navigate = AsyncMock()

        with (
            patch(
                "runners.enterprise.gsxt_home_health.GsxtHomeDiagnosticSession",
                return_value=fake_session,
            ),
            patch(
                "runners.enterprise.gsxt_home_health._navigate_and_capture",
                new=navigate,
            ),
            patch(
                "runners.enterprise.gsxt_home_health."
                "_enter_gsxt_via_bing_and_capture",
                new=enter_via_bing,
            ),
        ):
            result = await open_gsxt_home_with_recovery(context, page)

        self.assertEqual(enter_via_bing.await_count, 1)
        self.assertEqual(navigate.await_count, 0)
        self.assertEqual(fake_session.capture.await_count, 0)
        context.new_page.assert_not_awaited()
        self.assertEqual(result.health.state, GsxtHomeState.LOGIN_REQUIRED)


class GsxtDiagnosticListenerTests(unittest.TestCase):
    def test_listener_records_console_errors_and_failed_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            session = GsxtHomeDiagnosticSession(
                output_dir=Path(directory)
            )
            page = FakePage()
            session.attach(page)

            message = type(
                "Message",
                (),
                {"type": "error", "text": "script exploded"},
            )()
            request = type(
                "Request",
                (),
                {
                    "method": "GET",
                    "url": "https://www.gsxt.gov.cn/app.js?token=secret",
                    "resource_type": "script",
                    "failure": "net::ERR_FAILED",
                },
            )()
            response = type(
                "Response",
                (),
                {
                    "status": 403,
                    "url": "https://www.gsxt.gov.cn/app.js",
                    "request": request,
                },
            )()

            page.handlers["console"](message)
            page.handlers["pageerror"](RuntimeError("boom"))
            page.handlers["requestfailed"](request)
            page.handlers["response"](response)

            event_types = [item["event"] for item in session.events]
            self.assertEqual(
                event_types,
                ["console", "pageerror", "requestfailed", "http_error"],
            )
            request_event = session.events[2]
            self.assertNotIn("secret", request_event["url"])
            self.assertIn("REDACTED", request_event["url"])


class GsxtDiagnosticArtifactTests(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_saves_html_image_json_and_event_log(self):
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            session = GsxtHomeDiagnosticSession(output_dir=output_dir)
            page = FakePage()
            page.content = AsyncMock(return_value="<html><body>GSXT</body></html>")

            async def save_screenshot(*, path, full_page):
                self.assertTrue(full_page)
                Path(path).write_bytes(b"diagnostic-image")

            page.screenshot = AsyncMock(side_effect=save_screenshot)
            with patch(
                "runners.enterprise.gsxt_home_health.inspect_gsxt_home_dom",
                new=AsyncMock(return_value=ready_snapshot()),
            ):
                result = await session.capture(page, "首页快照")

            self.assertEqual(result.state, GsxtHomeState.READY)
            self.assertEqual(len(list(output_dir.glob("*.html"))), 1)
            self.assertEqual(len(list(output_dir.glob("*.png"))), 1)
            self.assertTrue((output_dir / "browser_events.json").exists())
            self.assertTrue((output_dir / "summary.json").exists())
            snapshot_files = [
                item
                for item in output_dir.glob("*.json")
                if item.name not in {"browser_events.json", "summary.json"}
            ]
            self.assertEqual(len(snapshot_files), 1)

    async def test_manual_recheck_keeps_latest_main_document_status(self):
        with tempfile.TemporaryDirectory() as directory:
            session = GsxtHomeDiagnosticSession(
                output_dir=Path(directory)
            )
            page = FakePage()
            page.content = AsyncMock(
                return_value="<html><body>GSXT</body></html>"
            )
            page.screenshot = AsyncMock()
            session.attach(page)
            request = type(
                "Request",
                (),
                {
                    "resource_type": "document",
                    "url": "https://www.gsxt.gov.cn/index.html",
                },
            )()
            response = type(
                "Response",
                (),
                {
                    "status": 412,
                    "url": "https://www.gsxt.gov.cn/index.html",
                    "request": request,
                },
            )()
            page.handlers["response"](response)

            with patch(
                "runners.enterprise.gsxt_home_health.inspect_gsxt_home_dom",
                new=AsyncMock(return_value=ready_snapshot()),
            ):
                first = await session.capture(page, "人工复查一")
                second = await session.capture(page, "人工复查二")

            self.assertEqual(first.main_document_status, 412)
            self.assertEqual(second.main_document_status, 412)
            self.assertEqual(first.state, GsxtHomeState.PAGE_NOT_READY)
            self.assertEqual(second.state, GsxtHomeState.PAGE_NOT_READY)


if __name__ == "__main__":
    unittest.main()
