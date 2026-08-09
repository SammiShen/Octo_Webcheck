import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ui_dashboard import (
    DashboardSnapshot,
    read_project_version,
    render_company_counter,
    render_metric_cards,
    snapshot_from_status,
    split_company_names,
)


class UiDashboardTests(unittest.TestCase):
    def test_company_counter_accepts_chinese_and_ascii_separators(self):
        names = split_company_names(
            "甲公司，乙公司\n丙公司, 甲公司；丁公司"
        )
        self.assertEqual(names, ["甲公司", "乙公司", "丙公司", "丁公司"])

    def test_idle_dashboard_does_not_invent_results(self):
        snapshot = snapshot_from_status("甲公司，乙公司")
        self.assertEqual(snapshot.total, 2)
        self.assertEqual(snapshot.completed, 0)
        self.assertEqual(snapshot.pending, 0)
        self.assertEqual(snapshot.failed, 0)
        self.assertEqual(snapshot.phase, "idle")

    def test_standard_runner_counts_are_parsed(self):
        status = """中国证监会网站批量检索完成。
共生成：4 条记录
HIT：1 条
NO_HIT：1 条
QUERY_FAILED：1 条
PENDING_MANUAL_REVIEW：1 条
"""
        snapshot = snapshot_from_status(
            "甲公司，乙公司，丙公司，丁公司",
            status,
            phase="finished",
        )
        self.assertEqual(snapshot.completed, 2)
        self.assertEqual(snapshot.pending, 1)
        self.assertEqual(snapshot.failed, 1)
        self.assertEqual(snapshot.phase, "manual")

    def test_zero_pending_summary_does_not_force_manual_state(self):
        status = """中国证监会网站批量检索完成。
共生成：2 条记录
HIT：1 条
NO_HIT：1 条
QUERY_FAILED：0 条
PENDING_MANUAL_REVIEW：0 条
"""
        snapshot = snapshot_from_status(
            "甲公司，乙公司",
            status,
            phase="finished",
        )
        self.assertEqual(snapshot.completed, 2)
        self.assertEqual(snapshot.pending, 0)
        self.assertEqual(snapshot.phase, "completed")

    def test_unprocessed_companies_are_shown_as_pending(self):
        status = """国家企业信用信息公示系统—行政处罚信息批量检索完成。
共生成：1 条记录
HIT：0 条
NO_HIT：0 条
QUERY_FAILED：0 条
PENDING_MANUAL_REVIEW：1 条
"""
        snapshot = snapshot_from_status(
            "甲公司，乙公司，丙公司",
            status,
            phase="finished",
        )
        self.assertEqual(snapshot.pending, 3)
        self.assertEqual(snapshot.completed, 0)

    def test_legacy_success_and_failure_summary_is_parsed(self):
        status = """工信部批量检索完成。
共处理：3 家公司
成功：2 家
失败：1 家
"""
        snapshot = snapshot_from_status(
            "甲公司，乙公司，丙公司",
            status,
            phase="finished",
        )
        self.assertEqual(snapshot.completed, 2)
        self.assertEqual(snapshot.failed, 1)
        self.assertEqual(snapshot.phase, "failed")

    def test_legacy_per_company_lines_are_parsed(self):
        status = """批量检索完成。
【1/2】甲公司：成功
【2/2】乙公司：失败 - 屏幕截图权限不足
"""
        snapshot = snapshot_from_status(
            "甲公司\n乙公司",
            status,
            phase="finished",
        )
        self.assertEqual(snapshot.completed, 1)
        self.assertEqual(snapshot.failed, 1)

    def test_rendered_cards_contain_only_snapshot_values(self):
        html = render_metric_cards(
            DashboardSnapshot(total=5, completed=2, pending=1, failed=0)
        )
        self.assertIn("公司总数", html)
        self.assertIn("待人工复核", html)
        self.assertIn('class="metric-value">5', html)
        self.assertIn('class="metric-value">0', html)

    def test_company_counter_reports_names_and_characters(self):
        html = render_company_counter("甲公司，乙公司")
        self.assertIn("2 家企业", html)
        self.assertIn("7 个字符", html)

    def test_project_version_reads_pyproject(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pyproject.toml").write_text(
                '[project]\nname = "octo"\nversion = "2.3.4"\n',
                encoding="utf-8",
            )
            self.assertEqual(read_project_version(root), "2.3.4")


if __name__ == "__main__":
    unittest.main()
