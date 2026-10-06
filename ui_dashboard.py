"""Pure helpers for the Octo Webcheck Gradio dashboard.

This module deliberately has no Gradio or Playwright dependency.  It only turns
the company input and the text already returned by the existing runners into
UI counters.  The runner output remains the source of truth; missing figures
are never invented.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from html import escape
from pathlib import Path
import re


COMPANY_SEPARATOR = re.compile(r"[\n\r,，;；]+")


@dataclass(frozen=True)
class DashboardSnapshot:
    total: int = 0
    completed: int = 0
    pending: int = 0
    failed: int = 0
    in_progress: int = 0
    phase: str = "idle"

    def to_state(self) -> dict[str, int | str]:
        return asdict(self)


def split_company_names(value: str | None) -> list[str]:
    """Count names for display without changing runner-side parsing."""

    names: list[str] = []
    seen: set[str] = set()
    for raw_name in COMPANY_SEPARATOR.split(value or ""):
        name = raw_name.strip()
        if name and name not in seen:
            names.append(name)
            seen.add(name)
    return names


def read_project_version(project_root: Path) -> str:
    """Read the real version from pyproject.toml, with a neutral fallback."""

    pyproject_path = project_root / "pyproject.toml"
    try:
        content = pyproject_path.read_text(encoding="utf-8")
    except OSError:
        return "未标注"

    match = re.search(
        r"(?ms)^\[project\].*?^version\s*=\s*[\"']([^\"']+)[\"']",
        content,
    )
    return match.group(1).strip() if match else "未标注"


def _summary_count(status_text: str, label: str) -> int | None:
    match = re.search(
        rf"(?m)^\s*{re.escape(label)}\s*[：:]\s*(\d+)",
        status_text,
    )
    return int(match.group(1)) if match else None


def _line_result_count(status_text: str, result: str) -> int:
    return len(
        re.findall(
            rf"(?m)^\s*【\d+/\d+】.*?[：:]\s*{re.escape(result)}(?:\s|$|-)",
            status_text,
        )
    )


def snapshot_from_status(
    company_text: str | None,
    status_text: str | None = None,
    *,
    phase: str = "idle",
) -> DashboardSnapshot:
    """Build truthful counters from an existing runner status message."""

    total = len(split_company_names(company_text))
    status = status_text or ""

    if phase == "running":
        return DashboardSnapshot(
            total=total,
            in_progress=total,
            phase="running",
        )

    hit = _summary_count(status, "HIT")
    no_hit = _summary_count(status, "NO_HIT")
    query_failed = _summary_count(status, "QUERY_FAILED")
    pending = _summary_count(status, "PENDING_MANUAL_REVIEW")

    has_standard_counts = any(
        count is not None
        for count in (hit, no_hit, query_failed, pending)
    )

    if has_standard_counts:
        completed = (hit or 0) + (no_hit or 0)
        failed = query_failed or 0
        pending_count = pending or 0
    else:
        summary_success = _summary_count(status, "成功")
        summary_failed = _summary_count(status, "失败")
        completed = (
            summary_success
            if summary_success is not None
            else _line_result_count(status, "成功")
        )
        failed = (
            summary_failed
            if summary_failed is not None
            else _line_result_count(status, "失败")
        )
        pending_count = 0

    is_finished_message = bool(
        re.search(r"批量(?:检索|查询).*完成|批量检索完成", status)
    )
    processed = completed + failed + pending_count

    # A runner may stop the batch safely after writing only part of the input.
    # Such untouched companies are "待处理", not silently completed.
    if is_finished_message and total > processed:
        pending_count += total - processed

    if phase == "idle" or not status.strip():
        resolved_phase = "idle"
    elif pending_count > 0 or (
        pending is None and "PENDING_MANUAL_REVIEW" in status
    ) or re.search(
        r"等待人工|请先|验证码|待人工复核",
        status,
    ):
        resolved_phase = "manual"
    elif is_finished_message and failed > 0:
        resolved_phase = "failed"
    elif is_finished_message:
        resolved_phase = "completed"
    elif re.search(r"失败|QUERY_FAILED|Error|Exception", status, re.I):
        resolved_phase = "failed"
    else:
        resolved_phase = "idle"

    in_progress = 0
    return DashboardSnapshot(
        total=total,
        completed=completed,
        pending=pending_count,
        failed=failed,
        in_progress=in_progress,
        phase=resolved_phase,
    )


def snapshot_from_state(
    company_text: str | None,
    state: dict[str, int | str] | None,
) -> DashboardSnapshot:
    """Refresh total/remaining figures while retaining the last real result."""

    state = state or {}
    total = len(split_company_names(company_text))
    completed = min(int(state.get("completed", 0) or 0), total)
    failed = min(int(state.get("failed", 0) or 0), max(total - completed, 0))
    pending = min(
        int(state.get("pending", 0) or 0),
        max(total - completed - failed, 0),
    )
    phase = str(state.get("phase", "idle"))
    in_progress = (
        max(total - completed - failed - pending, 0)
        if phase == "running"
        else 0
    )
    return DashboardSnapshot(
        total=total,
        completed=completed,
        pending=pending,
        failed=failed,
        in_progress=in_progress,
        phase=phase,
    )


def render_metric_cards(snapshot: DashboardSnapshot) -> str:
    cards = (
        ("total", "公司总数", snapshot.total, "待处理企业数量"),
        ("completed", "已完成", snapshot.completed, "检索完成"),
        ("pending", "待人工复核", snapshot.pending, "需人工复核结果"),
        ("failed", "检索失败", snapshot.failed, "检索失败数量"),
    )
    card_html = "".join(
        (
            f'<article class="metric-card metric-{tone}">'
            '<div class="metric-copy">'
            '<span class="metric-label">'
            '<span class="metric-mark" aria-hidden="true"></span>'
            f"{escape(label)}</span>"
            f'<strong class="metric-value">{value}</strong>'
            f'<span class="metric-note">{escape(note)}</span>'
            "</div></article>"
        )
        for tone, label, value, note in cards
    )
    return f'<section class="metrics-grid" aria-label="任务统计">{card_html}</section>'


def render_company_counter(company_text: str | None) -> str:
    count = len(split_company_names(company_text))
    character_count = len(company_text or "")
    return (
        '<div class="company-counter" aria-live="polite">'
        f"<span>{count} 家企业</span><span>{character_count} 个字符</span>"
        "</div>"
    )


def render_task_state(snapshot: DashboardSnapshot, site_name: str = "") -> str:
    labels = {
        "idle": ("待开始", "请按流程完成本次操作", "idle"),
        "running": ("运行中", "正在执行检索，请勿重复点击", "running"),
        "manual": ("等待人工处理", "请根据网站提示完成验证或复核", "manual"),
        "completed": ("已完成", "本次检索已完成", "completed"),
        "failed": ("已完成（含失败）", "请查看运行日志中的失败原因", "failed"),
    }
    title, description, tone = labels.get(snapshot.phase, labels["idle"])
    site_line = (
        f'<span class="task-site">当前站点：{escape(site_name)}</span>'
        if site_name
        else '<span class="task-site">尚未选择执行任务</span>'
    )
    return (
        f'<div class="task-state task-state-{tone}" aria-live="polite">'
        f'<span class="task-state-badge">{title}</span>'
        '<div class="task-state-copy">'
        f"{site_line}<span>{description}</span>"
        "</div></div>"
    )


def render_progress(snapshot: DashboardSnapshot) -> str:
    processed = snapshot.completed + snapshot.pending + snapshot.failed
    if snapshot.phase == "running":
        processed = snapshot.completed + snapshot.pending + snapshot.failed
    percentage = round((processed / snapshot.total) * 100) if snapshot.total else 0
    percentage = max(0, min(percentage, 100))
    rows = (
        ("已完成", snapshot.completed, "completed"),
        ("进行中", snapshot.in_progress, "running"),
        ("待处理", snapshot.pending, "pending"),
        ("失败", snapshot.failed, "failed"),
    )
    rows_html = "".join(
        f'<li><span class="progress-dot progress-{tone}"></span>'
        f'<span class="progress-label">{label}</span>'
        '<span class="progress-leader" aria-hidden="true"></span>'
        f"<strong>{value}</strong></li>"
        for label, value, tone in rows
    )
    return (
        '<div class="progress-panel" aria-live="polite">'
        '<div class="progress-track" role="progressbar" '
        f'aria-valuemin="0" aria-valuemax="100" aria-valuenow="{percentage}">'
        f'<span style="width:{percentage}%"></span></div>'
        f'<div class="progress-percent">{percentage}%</div>'
        f'<ul class="progress-list">{rows_html}</ul>'
        "</div>"
    )
