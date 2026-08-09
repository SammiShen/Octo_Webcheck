from datetime import datetime
import json
from pathlib import Path
import shutil
from collections.abc import Iterable, Mapping
from typing import Any

import pandas as pd

from runners.common.result_model import SearchRecord
from runners.common.runner_utils import safe_filename


PROJECT_ROOT = Path(__file__).resolve().parents[2]
OUTPUT_ROOT = PROJECT_ROOT / "output"


def create_batch_output_dir(site_name: str) -> Path:
    """
    创建批量检索输出目录，最末级文件夹只使用网站名。

    示例：
    output/20260713_231530_123456/国家网信办
    """
    time_text = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    safe_site_name = safe_filename(site_name.strip(), max_length=80).strip(
        " ._"
    )
    if not safe_site_name:
        raise ValueError("网站名不能为空。")

    output_dir = OUTPUT_ROOT / time_text / safe_site_name
    output_dir.mkdir(parents=True, exist_ok=True)

    return output_dir


def write_records_to_excel(
    records: Iterable[SearchRecord],
    excel_path: str | Path,
) -> Path:
    """
    将统一检索记录写入 Excel。
    """
    output_path = Path(excel_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    record_rows = [record.to_dict() for record in records]

    dataframe = pd.DataFrame(record_rows)
    dataframe.to_excel(output_path, index=False)

    return output_path


def write_results_to_json(
    results: Iterable[Mapping[str, Any]],
    json_path: str | Path,
) -> Path:
    """将已经标准化的结果写入 UTF-8 JSON 文件。"""
    output_path = Path(json_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(
            list(results),
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return output_path


def archive_output_dir(
    output_dir: str | Path,
    *,
    include_root: bool = False,
) -> str:
    """
    将输出目录压缩为 ZIP。

    ZIP 会保存在输出目录旁边。
    """
    directory = Path(output_dir)

    archive_kwargs = {
        "base_name": str(directory),
        "format": "zip",
        "root_dir": str(directory),
    }
    if include_root:
        archive_kwargs.update(
            root_dir=str(directory.parent),
            base_dir=directory.name,
        )

    zip_path = shutil.make_archive(**archive_kwargs)

    return zip_path
