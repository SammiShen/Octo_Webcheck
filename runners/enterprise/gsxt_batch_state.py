"""GSXT 批次断点；不负责网页查询或业务结果判定。"""

from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
from typing import Any

from runners.common import output_manager
from runners.common.result_model import CheckStatus, SearchRecord


CHECKPOINT_NAME = "GSXT批次进度.json"
GSXT_OUTPUT_NAME = "国家企业信用信息公示系统"
# 主体不唯一等业务待复核结果保持原判定；只重试技术上未完成的查询。
RETRY_ISSUES = {
    "LOGIN_REQUIRED", "ENVIRONMENT_CHECK_FAILED", "PAGE_NOT_READY",
    "PAGE_STRUCTURE_CHANGED", "QUERY_EXECUTION_FAILED",
    "CAPTCHA_MANUAL_TIMEOUT", "CAPTCHA_NOT_CLEARED",
    "PAGINATION_INCOMPLETE", "PAGINATION_UNCERTAIN", "RESULT_COUNT_UNCERTAIN",
    "EVIDENCE_CAPTURE_FAILED", "SYSTEM_CLOCK_EVIDENCE_CAPTURE_FAILED",
    "RESULT_STATE_TIMEOUT", "PAGE_LOAD_TIMEOUT", "BROWSER_DISCONNECTED",
    "SEARCH_REJECTED",
}


@dataclass
class GsxtBatchEntry:
    record: SearchRecord
    json_result: dict[str, Any]
    status_text: str
    retry: bool


@dataclass
class GsxtBatchState:
    output_dir: Path
    company_names: list[str]
    home_url: str
    entries: dict[int, GsxtBatchEntry] = field(default_factory=dict)
    phase: str = "paused"
    current_index: int | None = None
    last_error: str = ""

    @property
    def pending_indices(self) -> list[int]:
        return [
            index for index in range(1, len(self.company_names) + 1)
            if index not in self.entries or self.entries[index].retry
        ]

    def record_result(self, record, json_result, status_text, stop_batch):
        retry = (
            stop_batch
            or record.result_status == CheckStatus.QUERY_FAILED
            or bool(set(record.issues) & RETRY_ISSUES)
        )
        self.entries[record.index] = GsxtBatchEntry(
            record, json_result, status_text, retry,
        )

    def save(self) -> None:
        """先写临时文件再原子替换，崩溃时保留上一份完整断点。"""
        payload = {
            "version": 1,
            "company_names": self.company_names,
            "home_url": self.home_url,
            "phase": self.phase,
            "current_index": self.current_index,
            "last_error": self.last_error,
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "entries": [asdict(self.entries[i]) for i in sorted(self.entries)],
        }
        self.output_dir.mkdir(parents=True, exist_ok=True)
        target = self.output_dir / CHECKPOINT_NAME
        temporary = target.with_suffix(".json.tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)

    @classmethod
    def load(cls, path: Path) -> "GsxtBatchState":
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("version") != 1:
            raise ValueError("GSXT 批次进度版本不受支持。")
        names = payload["company_names"]
        if not isinstance(names, list) or not names or any(
            not isinstance(name, str) or not name.strip() for name in names
        ):
            raise ValueError("GSXT 批次进度中的企业清单无效。")
        state = cls(
            output_dir=path.parent,
            company_names=names,
            home_url=payload["home_url"],
            phase=payload["phase"],
            current_index=payload.get("current_index"),
            last_error=payload.get("last_error", ""),
        )
        for raw in payload["entries"]:
            values = raw["record"]
            if values.get("result_status") is not None:
                values["result_status"] = CheckStatus(values["result_status"])
            record = SearchRecord(**values)
            if (
                record.index not in range(1, len(names) + 1)
                or names[record.index - 1] != record.keyword
                or record.index in state.entries
                or not isinstance(raw["retry"], bool)
            ):
                raise ValueError("GSXT 批次进度中的企业编号或记录不一致。")
            state.entries[record.index] = GsxtBatchEntry(
                record, raw["json_result"], raw["status_text"], raw["retry"],
            )
        return state


def load_latest_gsxt_batch() -> GsxtBatchState | None:
    # 只恢复最近创建的批次；已完成时不能误恢复更早的旧批次。
    paths = sorted(output_manager.OUTPUT_ROOT.glob(
        f"*/{GSXT_OUTPUT_NAME}/{CHECKPOINT_NAME}"
    ))
    return GsxtBatchState.load(paths[-1]) if paths else None
