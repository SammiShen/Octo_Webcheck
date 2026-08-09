import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageFont

from runners.common.screenshot_manager import add_evidence_header


class EvidenceHeaderTests(unittest.TestCase):
    def test_header_extends_canvas_without_changing_original_pixels(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.png"
            target = Path(directory) / "target.png"
            Image.new("RGB", (500, 120), (12, 34, 56)).save(source)

            with patch(
                "runners.common.screenshot_manager._load_evidence_font",
                return_value=ImageFont.load_default(),
            ):
                add_evidence_header(
                    source,
                    query_item="Penalty search",
                    company_name="Example Ltd",
                    query_time="2026-07-21 12:00:00 +08:00",
                    source_url="https://example.test/detail",
                    output_path=target,
                )

            with Image.open(target) as combined:
                header_height = combined.height - 120
                self.assertGreater(header_height, 0)
                self.assertEqual(combined.getpixel((250, header_height)), (12, 34, 56))
                self.assertEqual(combined.getpixel((499, header_height + 119)), (12, 34, 56))


if __name__ == "__main__":
    unittest.main()
