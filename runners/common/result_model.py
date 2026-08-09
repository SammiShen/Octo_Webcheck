from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
import json
from typing import Any


def current_time_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class CheckStatus(StrEnum):
    """网核事项的标准业务结果。"""

    HIT = "HIT"
    NO_HIT = "NO_HIT"
    QUERY_FAILED = "QUERY_FAILED"
    PENDING_MANUAL_REVIEW = "PENDING_MANUAL_REVIEW"


@dataclass
class SearchRecord:
    """
    单次网站检索记录。

    extra_fields 用于保存某个网站独有的字段，例如：
    - 检索模块
    - 统一社会信用代码
    - 备注
    """

    index: int
    site_name: str
    keyword: str
    screenshot_file: str = ""
    page_title: str = ""
    url: str = ""
    checked_at: str = field(default_factory=current_time_text)
    status: str = "成功"
    error_message: str = ""
    extra_fields: dict[str, Any] = field(default_factory=dict)
    check_type: str = ""
    result_status: CheckStatus | None = None
    query_keyword: str = ""
    result_count: int | None = None
    evidence_files: list[str] = field(default_factory=list)
    needs_review: bool = False
    issues: list[str] = field(default_factory=list)

    def mark_success(
        self,
        *,
        page_title: str = "",
        url: str = "",
    ) -> None:
        self.status = "成功"
        self.page_title = page_title
        self.url = url
        self.error_message = ""
        self.checked_at = current_time_text()

    def mark_failed(self, error: Exception | str) -> None:
        self.status = "失败"
        self.error_message = str(error)
        self.checked_at = current_time_text()

    def set_extra(self, **fields: Any) -> None:
        self.extra_fields.update(fields)

    def set_check_result(
        self,
        result_status: CheckStatus | str,
        *,
        check_type: str | None = None,
        query_keyword: str | None = None,
        result_count: int | None = None,
        source_url: str | None = None,
        evidence_files: list[str] | None = None,
        needs_review: bool | None = None,
        issues: list[str] | None = None,
        error_message: str = "",
    ) -> None:
        """
        设置标准网核结果，并同步旧版技术状态字段。

        旧模块仍可继续使用 ``mark_success`` / ``mark_failed``；只有采用
        标准状态的新模块才会在 Excel 中增加标准字段。
        """
        normalized_status = CheckStatus(result_status)

        if result_count is not None and result_count < 0:
            raise ValueError("result_count 不能为负数。")

        self.result_status = normalized_status
        if check_type is not None:
            self.check_type = check_type
        self.query_keyword = query_keyword or self.keyword
        self.result_count = result_count
        if source_url is not None:
            self.url = source_url

        selected_evidence = (
            list(evidence_files)
            if evidence_files is not None
            else ([self.screenshot_file] if self.screenshot_file else [])
        )
        self.evidence_files = list(dict.fromkeys(selected_evidence))
        self.issues = list(dict.fromkeys(issues or []))

        if normalized_status in (CheckStatus.HIT, CheckStatus.NO_HIT):
            self.status = "成功"
            self.needs_review = False if needs_review is None else needs_review
            self.error_message = ""
        elif normalized_status is CheckStatus.QUERY_FAILED:
            self.status = "失败"
            self.needs_review = False if needs_review is None else needs_review
            self.error_message = error_message or "查询失败"
        else:
            self.status = "待人工复核"
            self.needs_review = True
            self.error_message = error_message

        self.checked_at = current_time_text()

    def to_standard_dict(self) -> dict[str, Any]:
        """返回跨网站可复用的标准结果结构。"""
        return {
            "company": self.keyword,
            "site": self.site_name,
            "check_type": self.check_type,
            "status": (
                self.result_status.value
                if self.result_status is not None
                else ""
            ),
            "query_keyword": self.query_keyword or self.keyword,
            "query_time": self.checked_at,
            "result_count": self.result_count,
            "source_url": self.url,
            "evidence_files": list(self.evidence_files),
            "needs_review": self.needs_review,
            "issues": list(self.issues),
        }

    def to_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {
            "序号": self.index,
            "检索网站": self.site_name,
            "检索关键词": self.keyword,
        }

        if self.check_type or self.result_status is not None:
            standard_row = self.to_standard_dict()
            standard_row["evidence_files"] = json.dumps(
                standard_row["evidence_files"],
                ensure_ascii=False,
            )
            standard_row["issues"] = json.dumps(
                standard_row["issues"],
                ensure_ascii=False,
            )
            row.update(standard_row)

        # 网站专属字段放在关键词之后。
        row.update(self.extra_fields)

        row.update(
            {
                "截图文件": self.screenshot_file,
                "网页标题": self.page_title,
                "URL": self.url,
                "检索时间": self.checked_at,
                "状态": self.status,
                "失败原因": self.error_message,
            }
        )

        return row
