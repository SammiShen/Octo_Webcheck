import unittest

from site_registry import (
    CSRC_DISHONEST_SEARCH_TASK,
    CSRC_PUBLIC_SEARCH_TASK,
    DISHONEST_JUDGMENT_DEBTORS,
    EXECUTION_DISCLOSURE_TASK,
    SERIOUS_DISHONEST_ENTITIES,
    build_query_plan,
    normalize_credit_china_checks,
)


class SiteRegistryTests(unittest.TestCase):
    def test_csrc_dishonest_search_can_be_planned_as_standalone_task(self):
        plan = build_query_plan(
            standalone_tasks=[CSRC_DISHONEST_SEARCH_TASK],
        )
        self.assertEqual(len(plan), 1)
        self.assertEqual(
            plan[0].task_key,
            CSRC_DISHONEST_SEARCH_TASK,
        )

    def test_csrc_public_search_can_be_planned_as_standalone_task(self):
        plan = build_query_plan(
            standalone_tasks=[CSRC_PUBLIC_SEARCH_TASK],
        )
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0].task_key, CSRC_PUBLIC_SEARCH_TASK)

    def test_credit_china_checks_are_ordered_and_deduplicated(self):
        checks = normalize_credit_china_checks(
            [
                SERIOUS_DISHONEST_ENTITIES,
                SERIOUS_DISHONEST_ENTITIES,
                DISHONEST_JUDGMENT_DEBTORS,
            ]
        )

        self.assertEqual(
            checks,
            (
                SERIOUS_DISHONEST_ENTITIES,
                DISHONEST_JUDGMENT_DEBTORS,
            ),
        )

    def test_execution_disclosure_is_only_planned_once(self):
        plan = build_query_plan(
            standalone_tasks=[EXECUTION_DISCLOSURE_TASK],
            credit_china_enabled=True,
            credit_china_checks=[
                DISHONEST_JUDGMENT_DEBTORS,
                DISHONEST_JUDGMENT_DEBTORS,
                SERIOUS_DISHONEST_ENTITIES,
            ],
        )

        execution_tasks = [
            task
            for task in plan
            if task.task_key == EXECUTION_DISCLOSURE_TASK
        ]
        self.assertEqual(len(execution_tasks), 1)
        self.assertEqual(
            execution_tasks[0].requested_by,
            (
                EXECUTION_DISCLOSURE_TASK,
                "credit_china.dishonest_judgment_debtors",
            ),
        )

    def test_unknown_credit_china_check_fails_before_execution(self):
        with self.assertRaisesRegex(ValueError, "未知的信用中国查询子项目"):
            build_query_plan(
                credit_china_enabled=True,
                credit_china_checks=["unknown_check"],
            )


if __name__ == "__main__":
    unittest.main()
