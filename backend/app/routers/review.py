"""开采方案重审检索与储量复评分批接口。

所有接口挂在 ``/api/plan-reviews`` 下，与通用资源路由分开，避免和既有
``/api/{module}`` 的 CRUD 路径互相抢占。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Request

from app.services import review

router = APIRouter(prefix="/api/plan-reviews", tags=["方案重审"])


def _filters_from_request(request: Request, body: dict[str, Any] | None = None) -> dict[str, Any]:
    merged: dict[str, Any] = dict(request.query_params)
    if body:
        nested = body.get("filters") or body.get("原筛选") or body.get("filter")
        if isinstance(nested, dict):
            merged.update(nested)
        for key, value in body.items():
            if key in {"filters", "原筛选", "filter", "batch_id", "scope", "limit", "size",
                      "page", "cursor", "selected", "locator", "action", "remark"}:
                continue
            merged.setdefault(key, value)
    return merged


def _bad(error: Exception) -> HTTPException:
    if isinstance(error, LookupError):
        return HTTPException(status_code=404, detail=str(error))
    return HTTPException(status_code=400, detail=str(error))


@router.get("", summary="重审检索说明")
def index() -> dict[str, Any]:
    return {
        "plans": "/api/plan-reviews/plans",
        "plan_detail": "/api/plan-reviews/plan?locator=...",
        "submissions": "/api/plan-reviews/submissions",
        "batches": "/api/plan-reviews/batches",
        "batch_page": "/api/plan-reviews/batches/{batch_id}",
        "batch_accept": "/api/plan-reviews/batches/{batch_id}/accept",
        "single_accept": "/api/plan-reviews/accept",
        "work_orders": "/api/plan-reviews/work-orders",
        "filters": [
            "方案编号", "矿种", "评估年", "原评估期限",
            "评估期限起", "评估期限止", "待重审", "矿区编号",
            "round", "submission_id",
        ],
        "locator": "方案编号 + 申请轮次 + 提交记录 id 的签名定位凭据；同一编号不同轮次互不混淆",
        "scopes": {
            "snapshot": "以启动时的检索范围为准；启动后新确认的轮次留待下一轮复查",
            "live": "受理时补入启动后仍符合原筛选的轮次，并实际创建工单",
        },
    }


@router.get("/plans", summary="按编号/矿种/评估期限检索待重审方案")
def list_plans(
    request: Request,
    cursor: str | None = Query(default=None, description="上一页返回的 next_cursor"),
    limit: int = Query(default=20, ge=1, le=200),
    size: int | None = Query(default=None, ge=1, le=200),
    page: int = Query(default=1, ge=1),
    scope: str = Query(default="snapshot"),
    selected: str | None = Query(default=None, description="已选中轮次的定位凭据"),
) -> dict[str, Any]:
    try:
        return review.search_plans(
            _filters_from_request(request),
            cursor=cursor,
            limit=size or limit,
            page=page,
            scope=scope,
            selected=selected,
        )
    except ValueError as error:
        raise _bad(error) from error


@router.get("/plan", summary="按重审定位凭据查验某轮次的储量依据")
def plan_detail(locator: str = Query(..., description="轮次定位凭据")) -> dict[str, Any]:
    try:
        return review.get_plan(locator)
    except (ValueError, LookupError) as error:
        raise _bad(error) from error


@router.post("/batches", summary="启动一轮储量复查并获得办理批次号")
def start_batch(
    request: Request,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    try:
        return review.create_batch(
            _filters_from_request(request, payload),
            scope=str(payload.get("scope") or "snapshot"),
            limit=int(payload.get("limit") or payload.get("size") or 20),
            selected=payload.get("selected"),
        )
    except ValueError as error:
        raise _bad(error) from error


@router.get("/batches/{batch_id}", summary="用办理批次号继续翻页")
def read_batch(
    request: Request,
    batch_id: str,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=200),
    size: int | None = Query(default=None, ge=1, le=200),
    page: int = Query(default=1, ge=1),
    selected: str | None = Query(default=None),
) -> dict[str, Any]:
    try:
        return review.batch_page(
            batch_id,
            cursor=cursor,
            limit=size or limit,
            page_no=page,
            selected=selected,
        )
    except (ValueError, LookupError) as error:
        raise _bad(error) from error


@router.post("/batches/{batch_id}/accept", summary="储量评估端按批次受理本轮复查")
def accept_batch(
    request: Request,
    batch_id: str,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    """只提交批次号、原筛选和启动复查；无需从新列表逐单勾选。"""
    try:
        return review.accept_batch(
            batch_id,
            raw_filters=_filters_from_request(request, payload) or None,
            locator=payload.get("locator"),
        )
    except (ValueError, LookupError) as error:
        raise _bad(error) from error


def accept_one(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    locator = str(payload.get("locator") or "").strip()
    if not locator:
        raise HTTPException(status_code=400, detail="缺少重审定位凭据 locator")
    try:
        return review.accept_locator(locator, batch_id=payload.get("batch_id"))
    except (ValueError, LookupError) as error:
        raise _bad(error) from error


@router.post("/accept", summary="按重审定位凭据受理单个轮次")
def accept(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """储量评估端只提交 locator（可附批次号），返回原评估与继续审核所缺材料。"""
    return accept_one(payload)


@router.post("/re-review", summary="按定位凭据发起某一轮次的储量复评")
def re_review(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """与 /accept 等价；审核员选中轮次后用它继续查验储量依据。"""
    return accept_one(payload)


@router.post("/plan/re-review", summary="按定位凭据对指定轮次发起储量复评")
def plan_re_review(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return accept_one(payload)


@router.post("/submissions", status_code=201, summary="登记新的方案提交轮次")
def create_submission(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    values = payload.get("values") if isinstance(payload.get("values"), dict) else payload
    confirm = bool(payload.get("confirm") or payload.get("提交确认"))
    try:
        return review.create_submission(values, confirm=confirm)
    except (ValueError, LookupError) as error:
        raise _bad(error) from error


@router.patch("/plan", summary="维护某轮次的引用评估期限/矿种")
def update_plan(
    locator: str = Query(..., description="轮次定位凭据"),
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    try:
        return review.update_assessment(
            locator,
            assessment_year=payload.get("评估年") or payload.get("assessment_year"),
            assessment_deadline=payload.get("原评估期限") or payload.get("assessment_deadline"),
            mineral=payload.get("矿种") or payload.get("mineral"),
            plan_status=payload.get("status") or payload.get("方案状态"),
        )
    except (ValueError, LookupError) as error:
        raise _bad(error) from error


@router.get("/work-orders", summary="查回已受理的复查工单")
def work_orders(
    batch_id: str | None = Query(default=None),
    locator: str | None = Query(default=None),
) -> dict[str, Any]:
    return review.list_work_orders(batch_id=batch_id, locator=locator)


@router.get("/work-orders/{work_order_no}", summary="复查工单详情")
def work_order(work_order_no: str) -> dict[str, Any]:
    try:
        return review.get_work_order(work_order_no)
    except LookupError as error:
        raise _bad(error) from error
