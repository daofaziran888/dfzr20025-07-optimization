"""方案重审检索、稳定分页与储量复评分批的接口契约测试。"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.services import review


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {
                "WORKBENCH_DB": str(Path(temp) / "workbench.sqlite3"),
                "REVIEW_TODAY": "2026-12-06",
            })
        )
        # 重新载入 store，让种子数据指向本测试的独立库。
        import importlib
        import app.store
        importlib.reload(app.store)
        import app.services.review
        importlib.reload(app.services.review)
        self.review = app.services.review

    # -- 检索与稳定分页 ---------------------------------------------------
    def test_filters_by_number_mineral_and_assessment_year(self):
        result = self.review.search_plans({"矿种": "钼矿", "评估年": "2025"})
        self.assertEqual(result["total"], 1)
        item = result["items"][0]
        self.assertEqual(item["plan_no"], "PLAN-HN-202502")
        self.assertEqual(item["assessment_year"], 2025)
        self.assertEqual(item["assessment_deadline"], "2028-10-14")

    def test_pagination_is_stable_when_new_round_appears(self):
        self._create_confirmed("PLAN-PAGE-001", "综采首轮")
        self._create_confirmed("PLAN-PAGE-001", "综采第二版")
        page = self.review.search_plans({"方案编号": "PLAN-PAGE-001"}, limit=1)
        self.assertEqual(page["total"], 2)
        cursor = page["next_cursor"]
        self.assertIsNotNone(cursor)
        # 翻页未完成时补报一个同编号的新轮次并入检索范围。
        created = self._create_confirmed("PLAN-PAGE-001", "综采补报")
        page2 = self.review.search_plans({"方案编号": "PLAN-PAGE-001"}, cursor=cursor)
        self.assertTrue(all(
            item["locator"] != created["locator"] for item in page2["items"]
        ))
        tail = []
        cursor = page2["next_cursor"]
        while cursor:
            page3 = self.review.search_plans({"方案编号": "PLAN-PAGE-001"}, cursor=cursor)
            tail.extend(page3["items"])
            cursor = page3["next_cursor"]
        # 第一页之后的新轮次最多出现一次，且不会重复已经翻过的第二轮。
        self.assertLessEqual(
            sum(item["locator"] == created["locator"] for item in tail), 1
        )
        seen = [item["round"] for item in page["items"]] + [item["round"] for item in tail]
        self.assertEqual(seen, sorted(set(seen)))

    def test_cursor_reuses_original_filters_when_not_resent(self):
        first = self.review.search_plans({"矿种": "无烟煤"}, limit=1)
        self.assertEqual(first["items"][0]["mineral"], "无烟煤")
        nxt = self.review.search_plans({}, cursor=first["next_cursor"], limit=5)
        self.assertEqual({item["mineral"] for item in nxt["items"]}, {"无烟煤"})
        self.assertEqual(nxt["filters"], {"mineral": "无烟煤"})

    def test_selected_plan_still_locatable_on_next_page(self):
        first = self.review.search_plans({}, limit=1)
        selected = first["items"][0]["locator"]
        nxt = self.review.search_plans({}, cursor=first["next_cursor"], selected=selected)
        self.assertEqual(nxt["selected"]["locator"], selected)
        self.assertEqual(nxt["selected"]["submission_id"], first["items"][0]["submission_id"])

    def test_same_number_different_rounds_select_specific_round(self):
        created = self.review.create_submission({
            "矿区编号": "ZONE-SX-001",
            "方案编号": "PLAN-SX-202501",
            "开采方式": "综采补报",
            "设计产能": "320万吨/年",
            "设计年限": "10年",
            "编制单位": "中煤科工集团",
        }, confirm=True)
        self.assertEqual(created["round"], 2)
        original = self.review.get_plan(self._locator("PLAN-SX-202501"))
        self.assertEqual(original["round"], 1)
        detail = self.review.get_plan(created["locator"])
        self.assertEqual(detail["round"], 2)
        self.assertNotEqual(detail["submission_id"], original["submission_id"])

    # -- 批次与受理 -------------------------------------------------------
    def test_snapshot_batch_ignores_late_round_but_leaves_it_for_next_round(self):
        first = self._create_confirmed("PLAN-SNAP-001", "深孔爆破首轮", zone="ZONE-SC-003")
        batch = self.review.create_batch({"方案编号": "PLAN-SNAP-001"}, scope="snapshot")
        self.assertEqual(batch["total"], 1)
        late = self._create_confirmed("PLAN-SNAP-001", "深孔爆破补报", zone="ZONE-SC-003")
        self.assertEqual(late["round"], 2)
        page = self.review.batch_page(batch["batch_id"])
        self.assertTrue(all(item["round"] == 1 for item in page["items"]))
        accepted = self.review.accept_batch(
            batch["batch_id"], raw_filters={"方案编号": "PLAN-SNAP-001"}
        )
        self.assertEqual(accepted["created"], 1)
        self.assertEqual(accepted["work_orders"][0]["round"], 1)
        self.assertEqual(accepted["work_orders"][0]["submission_id"], first["submission_id"])
        self.assertEqual(self.review.list_work_orders(
            locator=late["locator"])["total"], 0)
        follow_up = self.review.create_batch(
            {"方案编号": "PLAN-SNAP-001", "round": 2}, scope="snapshot"
        )
        self.assertEqual(follow_up["total"], 1)
        self.assertEqual(follow_up["items"][0]["round"], 2)

    def test_live_batch_includes_late_round_and_creates_work_order(self):
        self._create_confirmed("PLAN-LIVE-001", "深孔爆破首轮", zone="ZONE-SC-003")
        batch = self.review.create_batch({"方案编号": "PLAN-LIVE-001"}, scope="live")
        self.assertEqual(batch["total"], 1)
        late = self._create_confirmed("PLAN-LIVE-001", "深孔爆破补报", zone="ZONE-SC-003")
        page = self.review.batch_page(batch["batch_id"])
        self.assertTrue(any(item["locator"] == late["locator"] for item in page["items"]))
        accepted = self.review.accept_batch(
            batch["batch_id"], raw_filters={"方案编号": "PLAN-LIVE-001"}
        )
        self.assertEqual(accepted["created"], 2)
        self.assertEqual(
            {order["locator"] for order in accepted["work_orders"]},
            {page["items"][0]["locator"], late["locator"]},
        )

    def test_accept_is_idempotent_after_browsing_interruption(self):
        self._create_confirmed("PLAN-IDEM-001", "露天开采首轮", zone="ZONE-HN-002")
        batch = self.review.create_batch({"方案编号": "PLAN-IDEM-001"}, scope="snapshot")
        accepted = self.review.accept_batch(
            batch["batch_id"], raw_filters={"方案编号": "PLAN-IDEM-001"})
        self.assertEqual(accepted["created"], 1)
        order_no = accepted["work_orders"][0]["work_order_no"]
        replay = self.review.accept_batch(
            batch["batch_id"], raw_filters={"方案编号": "PLAN-IDEM-001"})
        self.assertEqual(replay["created"], 0)
        self.assertEqual(replay["existing"], 1)
        self.assertEqual(replay["work_orders"][0]["work_order_no"], order_no)
        self.assertEqual(
            self.review.list_work_orders(batch_id=batch["batch_id"])["total"], 1
        )

    def test_accept_requires_matching_original_filters(self):
        self._create_confirmed("PLAN-SX-202501", "综采首轮", zone="ZONE-SX-001")
        batch = self.review.create_batch({"矿种": "无烟煤"}, scope="snapshot")
        with self.assertRaises(ValueError):
            self.review.accept_batch(batch["batch_id"], raw_filters={"矿种": "钼矿"})

    def test_expired_assessment_still_locatable_and_accepted(self):
        locator = self._locator("PLAN-HN-202502")
        item = self.review.update_assessment(locator, assessment_deadline="2020-01-01")
        self.assertTrue(item["evidence_expired"])
        self.assertTrue(item["re_review"]["startable"])
        self.assertEqual(self.review.get_plan(locator)["plan_no"], "PLAN-HN-202502")
        result = self.review.accept_locator(locator)
        self.assertEqual(result["work_order"]["round"], 1)
        self.assertEqual(
            result["original_assessment"]["deadline"], "2025-10-15至2028-10-14"
        )
        self.assertIn("有效期内的储量评估报告", result["missing_materials"])

    def test_accepting_first_round_never_touches_new_round(self):
        original = self.review.get_plan(self._locator("PLAN-SX-202501"))
        late = self.review.create_submission({
            "矿区编号": "ZONE-SX-001",
            "方案编号": "PLAN-SX-202501",
            "开采方式": "综采补报",
            "设计产能": "320万吨/年",
            "设计年限": "10年",
            "编制单位": "中煤科工集团",
        }, confirm=True)
        accepted = self.review.accept_locator(original["locator"])
        self.assertEqual(accepted["work_order"]["round"], 1)
        self.assertEqual(len(self.review.list_work_orders(
            locator=late["locator"])["items"]), 0)
        # 结束这轮浏览后重新检索，新轮次可独立发起复评。
        fresh = self.review.create_batch(
            {"方案编号": "PLAN-SX-202501", "round": 2}, scope="snapshot"
        )
        self.assertEqual(fresh["total"], 1)
        self.assertEqual(fresh["items"][0]["round"], 2)

    def test_batch_page_rejects_foreign_cursor(self):
        batch = self.review.create_batch({}, scope="snapshot", limit=1)
        other = self.review.create_batch({}, scope="snapshot", limit=1)
        with self.assertRaises(ValueError):
            self.review.batch_page(batch["batch_id"], cursor=other["next_cursor"])

    # -- 辅助 -------------------------------------------------------------
    def _locator(self, plan_no: str, round_no: int = 1) -> str:
        index = self.review.ReviewSearch()
        row = next(
            row for row in index.rows
            if row.get("方案编号") == plan_no and index.round_of(row) == round_no
        )
        return index.item(row)["locator"]

    def _confirm_submission(self, plan_no: str) -> dict:
        index = self.review.ReviewSearch()
        row = next(
            row for row in index.rows
            if row.get("方案编号") == plan_no and not index.eligible(row)
        )
        with self.review.store.edit("plan"):
            rows = self.review.store.rows("plan")
            target = next(item for item in rows if int(item["id"]) == int(row["id"]))
            target["status"] = "已确认"
            target["pending"] = False
        return self.review.get_plan(index.item(row)["locator"])

    def _create_confirmed(
        self,
        plan_no: str,
        method: str,
        *,
        zone: str = "ZONE-SX-001",
    ) -> dict:
        return self.review.create_submission({
            "矿区编号": zone,
            "方案编号": plan_no,
            "开采方式": method,
            "设计产能": "200万吨/年",
            "设计年限": "10年",
            "编制单位": "中煤科工集团",
        }, confirm=True)


if __name__ == "__main__":
    unittest.main()
