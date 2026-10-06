"""用真实 GSXT 详情页的行政处罚板块结构，在无头浏览器里验证判定脚本。"""

import unittest

from runners.common.result_model import CheckStatus
from runners.enterprise.gsxt_runner import (
    classify_penalty_state,
    inspect_penalty_section,
)

try:
    from playwright.async_api import async_playwright
except ImportError:  # pragma: no cover
    async_playwright = None

HEADER = (
    "<tr role='row'><th>序号</th><th>决定书文号</th><th>违法行为类型</th>"
    "<th>行政处罚内容</th><th>决定机关名称</th><th>处罚决定日期</th>"
    "<th>公示日期</th><th>详情</th></tr>"
)
EMPTY_ROW = (
    "<tr class='odd'><td valign='top' colspan='8' class='dataTables_empty'>"
    "暂无行政处罚信息</td></tr>"
)


def penalty_page(info: str, body: str, pager: str = "", processing: bool = False) -> str:
    display = "block" if processing else "none"
    return f"""<html><body>
    <div class="result-menu"><div class="result-menu__sub-btn">行政处罚信息</div></div>
    <div class="wrap-ncase wrap"><div class="warning_punish">
      <div class="classify flex justify-between" id="punishMentAll">
        <div class="font-semibold">行政处罚信息</div>
      </div>
      <div id="needPaging_punish_wrapper" class="dataTables_wrapper">
        <table class="display dataTable" id="needPaging_punish">
          <thead>{HEADER}</thead><tbody>{body}</tbody>
        </table>
        <div class="dataTables_processing" style="display: {display};">正在加载，请稍候</div>
        <div class="row">
          <div class="col-sm-5"><div class="dataTables_info">{info}</div></div>
          <div class="col-sm-7"><ul class="pagination">{pager}</ul></div>
        </div>
      </div>
    </div></div></body></html>"""


def record_rows(count: int) -> str:
    return "".join(
        f"<tr><td>{i}</td><td>文号{i}</td><td>类型</td><td>罚款</td>"
        f"<td>某局</td><td>2025-01-01</td><td>2025-02-01</td><td>详情</td></tr>"
        for i in range(1, count + 1)
    )


@unittest.skipIf(async_playwright is None, "playwright 未安装")
class GsxtPenaltyDomTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._playwright = await async_playwright().start()
        try:
            self._browser = await self._playwright.chromium.launch()
        except Exception as error:  # pragma: no cover
            await self._playwright.stop()
            self.skipTest(f"无法启动 Chromium：{error}")
        self.page = await self._browser.new_page()

    async def asyncTearDown(self):
        await self._browser.close()
        await self._playwright.stop()

    async def inspect(self, html: str):
        await self.page.set_content(html)
        state = await inspect_penalty_section(self.page)
        return state, classify_penalty_state(state)

    async def test_new_layout_empty_table_is_no_hit(self):
        state, outcome = await self.inspect(
            penalty_page("共 查询到 0 条记录    共 0 页", EMPTY_ROW)
        )
        self.assertEqual(state["row_count"], 0)
        self.assertEqual(state["result_count"], 0)
        self.assertEqual(outcome.status, CheckStatus.NO_HIT)

    async def test_new_layout_multi_page_hit_reads_total(self):
        pager = (
            "<li class='paginate_button active'><a href='#'>1</a></li>"
            "<li class='paginate_button'><a href='#'>2</a></li>"
            "<li class='paginate_button next'><a href='#'>下一页</a></li>"
        )
        state, outcome = await self.inspect(
            penalty_page("共 查询到 12 条记录    共 2 页", record_rows(10), pager)
        )
        self.assertEqual(state["current_page"], 1)
        self.assertEqual(outcome.status, CheckStatus.HIT)
        self.assertEqual((outcome.result_count, outcome.total_pages), (12, 2))

    async def test_legacy_count_text_still_supported(self):
        _, outcome = await self.inspect(
            penalty_page("共 3 条 共 1 页", record_rows(3))
        )
        self.assertEqual(outcome.status, CheckStatus.HIT)
        self.assertEqual(outcome.result_count, 3)

    async def test_placeholder_while_loading_is_not_judged(self):
        state, outcome = await self.inspect(
            penalty_page("共 查询到 0 条记录    共 0 页", EMPTY_ROW, processing=True)
        )
        self.assertTrue(state["loading"])
        self.assertIsNone(outcome)


if __name__ == "__main__":
    unittest.main()
