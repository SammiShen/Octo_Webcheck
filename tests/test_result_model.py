import json
import unittest

from runners.common.result_model import CheckStatus, SearchRecord


class SearchRecordStatusTests(unittest.TestCase):
    def test_legacy_record_keeps_existing_excel_shape(self):
        record = SearchRecord(index=1, site_name="旧网站", keyword="甲公司")

        row = record.to_dict()

        self.assertNotIn("check_type", row)
        self.assertNotIn("evidence_files", row)
        self.assertEqual(row["状态"], "成功")

    def test_hit_exposes_standard_result_without_breaking_legacy_status(self):
        record = SearchRecord(
            index=1,
            site_name="信用中国",
            keyword="甲公司",
            check_type="serious_dishonest_entities",
            screenshot_file="001.png",
        )

        record.set_check_result(
            CheckStatus.HIT,
            check_type="serious_dishonest_entities",
            result_count=2,
            source_url="https://example.test/result",
            evidence_files=["001.png"],
        )

        standard = record.to_standard_dict()
        row = record.to_dict()
        self.assertEqual(standard["status"], "HIT")
        self.assertEqual(standard["result_count"], 2)
        self.assertFalse(standard["needs_review"])
        self.assertEqual(record.status, "成功")
        self.assertEqual(json.loads(row["evidence_files"]), ["001.png"])

    def test_pending_review_is_never_legacy_success(self):
        record = SearchRecord(index=1, site_name="信用中国", keyword="甲公司")

        record.set_check_result(
            CheckStatus.PENDING_MANUAL_REVIEW,
            check_type="government_procurement_blacklist",
            issues=["NOT_IMPLEMENTED"],
        )

        self.assertEqual(record.status, "待人工复核")
        self.assertTrue(record.needs_review)
        self.assertEqual(record.issues, ["NOT_IMPLEMENTED"])

    def test_query_failed_is_not_no_hit(self):
        record = SearchRecord(index=1, site_name="信用中国", keyword="甲公司")

        record.set_check_result(
            CheckStatus.QUERY_FAILED,
            check_type="serious_dishonest_entities",
            error_message="页面加载失败",
        )

        self.assertEqual(record.result_status, CheckStatus.QUERY_FAILED)
        self.assertEqual(record.status, "失败")
        self.assertEqual(record.error_message, "页面加载失败")


if __name__ == "__main__":
    unittest.main()
