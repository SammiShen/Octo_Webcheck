import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from runners.common import output_manager
from runners.common.runner_utils import company_screenshot_filename


class CompanyScreenshotFilenameTests(unittest.TestCase):
    def test_primary_screenshot_uses_number_company_site_order(self):
        self.assertEqual(
            company_screenshot_filename(1, "甲公司", "裁判文书网"),
            "001_甲公司_裁判文书网.png",
        )

    def test_secondary_screenshot_keeps_same_stem_and_adds_detail(self):
        self.assertEqual(
            company_screenshot_filename(
                12,
                "乙公司",
                "中国证监会网站",
                detail="电脑时间现场",
            ),
            "012_乙公司_中国证监会网站_电脑时间现场.png",
        )

    def test_invalid_path_characters_are_sanitized(self):
        self.assertEqual(
            company_screenshot_filename(
                3,
                "甲/乙:公司",
                "网站?名称",
            ),
            "003_甲_乙_公司_网站_名称.png",
        )

    def test_long_chinese_name_stays_within_macos_filename_limit(self):
        filename = company_screenshot_filename(
            999,
            "超长企业名称" * 40,
            "国家企业信用信息公示系统",
            detail="行政处罚_第001页_共999页",
        )

        self.assertLessEqual(len(filename.encode("utf-8")), 240)
        self.assertTrue(filename.startswith("999_"))
        self.assertIn("_国家企业信用信息公示系统_", filename)
        self.assertTrue(filename.endswith(".png"))

    def test_index_must_be_positive(self):
        with self.assertRaises(ValueError):
            company_screenshot_filename(0, "甲公司", "裁判文书网")


class SiteOutputDirectoryTests(unittest.TestCase):
    def test_site_name_is_final_folder_and_zip_root(self):
        with tempfile.TemporaryDirectory() as directory:
            output_root = Path(directory)
            with patch.object(output_manager, "OUTPUT_ROOT", output_root):
                site_dir = output_manager.create_batch_output_dir(
                    "裁判文书网"
                )

            self.assertEqual(site_dir.name, "裁判文书网")
            self.assertEqual(site_dir.parent.parent, output_root)
            (site_dir / "001_甲公司_裁判文书网.png").write_bytes(b"png")

            zip_path = output_manager.archive_output_dir(
                site_dir,
                include_root=True,
            )
            with ZipFile(zip_path) as archive:
                self.assertIn(
                    "裁判文书网/001_甲公司_裁判文书网.png",
                    archive.namelist(),
                )


if __name__ == "__main__":
    unittest.main()
