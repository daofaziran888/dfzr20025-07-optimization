"""开采方案领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService, _decode_page_cursor, _encode_page_cursor


class PlanService(BaseModuleService):
    MODULE = "plan"
    ENTITY = "开采方案"
    OPERATION_TERM = "提交确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["矿区编号", "方案编号", "开采方式", "设计产能", "设计年限", "编制单位", "审核状态"]
    REQUIRED_FIELDS = ["矿区编号", "方案编号", "开采方式"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交确认": "待确认", "提交开采方案": "已确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def extract_filters(self, params) -> dict[str, Any]:
        """方案检索支持编号、矿种、原评估期限与评估年。

        矿种、评估年、原评估期限不是方案记录自身的字段：矿种取自矿区登记或
        储量评估，评估年/期限取自关联的储量评估；这些条件由重审检索统一求解，
        其余方案字段仍按包含匹配。
        """
        from app.services import review

        own = {"矿区编号", "方案编号", "开采方式", "设计产能", "设计年限", "编制单位", "审核状态"}
        merged = {
            key: value.strip()
            for key, value in params.items()
            if key in own and value.strip()
        }
        for key in ("矿种", "mineral", "评估年", "assessment_year",
                    "原评估期限", "评估期限", "评估期限起", "评估期限止",
                    "待重审", "due_only", "round", "申请轮次", "轮次"):
            if key in params and params[key].strip():
                merged[key] = params[key].strip()
        return merged

    def page_entries(
        self,
        *,
        filters: dict[str, Any] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
        cursor: str | None = None,
        selected: str | None = None,
    ) -> tuple[list[dict[str, Any]], int, str | None]:
        from app.services import review

        filters = filters or {}
        if not any(key in filters for key in review.FILTER_ALIASES["mineral"]
                   + review.FILTER_ALIASES["assessment_year"]
                   + review.FILTER_ALIASES["assessment_deadline"]
                   + review.FILTER_ALIASES["due_only"]
                   + review.FILTER_ALIASES["round"]):
            return super().page_entries(
                filters=filters, keyword=keyword, status=status, page=page,
                size=size, cursor=cursor, selected=selected,
            )

        # 先按编号/矿种/评估期限过滤，再按申请轮次排序，走同一套键集游标。
        result = review.search_plans(
            filters, cursor=cursor, limit=size, page=page,
            scope=review.SCOPE_LIVE, selected=selected,
        )
        rows: list[dict[str, Any]] = []
        for item in result["items"]:
            plan = dict(item["plan"])
            plan["status"] = item["plan_status"]
            plan["矿种"] = item["mineral"]
            plan["申请轮次"] = item["round"]
            plan["评估年"] = item["assessment_year"]
            plan["原评估期限"] = item["assessment_deadline"]
            plan["locator"] = item["locator"]
            plan["re_review"] = item["re_review"]
            rows.append(plan)
        return rows, result["total"], result["next_cursor"]

    def decorate_page(self, result, *, filters=None, selected=None, next_cursor=None):
        page = super().decorate_page(
            result, filters=filters, selected=selected, next_cursor=next_cursor)
        if selected and str(selected).isdigit():
            entry = self.get_entry(int(selected))
            page.selected = entry
        return page
