"""网站任务注册、查询组展开与批内去重。"""

from collections.abc import Iterable
from dataclasses import dataclass


CREDIT_CHINA_GROUP = "credit_china"

SERIOUS_DISHONEST_ENTITIES = "serious_dishonest_entities"
GOVERNMENT_PROCUREMENT_BLACKLIST = "government_procurement_blacklist"
DISHONEST_JUDGMENT_DEBTORS = "dishonest_judgment_debtors"

EXECUTION_DISCLOSURE_TASK = "execution_disclosure"
CSRC_PUBLIC_SEARCH_TASK = "csrc_public_search"
CSRC_DISHONEST_SEARCH_TASK = "csrc_dishonest_search"

CREDIT_CHINA_CHECK_TO_TASK = {
    SERIOUS_DISHONEST_ENTITIES: (
        "credit_china.serious_dishonest_entities"
    ),
    GOVERNMENT_PROCUREMENT_BLACKLIST: (
        "credit_china.government_procurement_blacklist"
    ),
    # 信用中国页面的该入口最终跳转至中国执行信息公开网。这里映射到
    # 已有任务键，调度器会在任何浏览器调用发生前完成去重。
    DISHONEST_JUDGMENT_DEBTORS: EXECUTION_DISCLOSURE_TASK,
}


@dataclass(frozen=True)
class PlannedTask:
    """一次批任务中去重后的规范任务。"""

    task_key: str
    requested_by: tuple[str, ...]


def normalize_credit_china_checks(
    checks: Iterable[str],
) -> tuple[str, ...]:
    """校验并按原顺序去除重复的信用中国子项目。"""
    normalized: list[str] = []
    seen: set[str] = set()

    for raw_check in checks:
        check = str(raw_check).strip()
        if not check:
            continue
        if check not in CREDIT_CHINA_CHECK_TO_TASK:
            raise ValueError(f"未知的信用中国查询子项目：{check}")
        if check not in seen:
            normalized.append(check)
            seen.add(check)

    return tuple(normalized)


def build_query_plan(
    *,
    standalone_tasks: Iterable[str] = (),
    credit_china_enabled: bool = False,
    credit_china_checks: Iterable[str] = (),
) -> tuple[PlannedTask, ...]:
    """
    生成规范化、已去重的批任务计划。

    ``dishonest_judgment_debtors`` 与独立的
    ``execution_disclosure`` 会落到同一个任务键，因此同一批只执行一次。
    """
    task_order: list[str] = []
    sources_by_task: dict[str, list[str]] = {}

    def add_task(task_key: str, source: str) -> None:
        normalized_key = str(task_key).strip()
        if not normalized_key:
            raise ValueError("任务键不能为空。")

        if normalized_key not in sources_by_task:
            task_order.append(normalized_key)
            sources_by_task[normalized_key] = []

        if source not in sources_by_task[normalized_key]:
            sources_by_task[normalized_key].append(source)

    for task_key in standalone_tasks:
        normalized_key = str(task_key).strip()
        if normalized_key:
            add_task(normalized_key, normalized_key)

    if credit_china_enabled:
        for check in normalize_credit_china_checks(credit_china_checks):
            add_task(
                CREDIT_CHINA_CHECK_TO_TASK[check],
                f"{CREDIT_CHINA_GROUP}.{check}",
            )

    return tuple(
        PlannedTask(
            task_key=task_key,
            requested_by=tuple(sources_by_task[task_key]),
        )
        for task_key in task_order
    )
