"""开采方案重审检索与储量复评分批服务。

本模块在既有 ``plan`` / ``zone`` / ``reserve`` 记录之上做组合查询，不复制业务
字段；批次、复查工单使用同一 SQLite 库中的独立表，以便依靠唯一约束保证重复
提交不会重复派发任务。

关键约定：

* 一个“申请轮次”由 ``(方案编号, 申请轮次)`` 唯一定位；定位凭据还包含提交记录
  id，查询同一方案编号的不同轮次时可以精确选中。
* 检索过滤在前，分页按 ``(方案编号, 申请轮次, 提交记录 id)`` 做键集（keyset）
  排序。游标自带过滤条件与锚点，因此确认结果在任意位置插入都不会让已翻过的
  对象重复。
* 批次分为 ``snapshot``（以启动时的范围为准）与 ``live``（受理时把新符合条件
  的轮次补充进本批次）两种口径；两种口径都不会吞掉下一批的候选。
* 工单以定位凭据唯一，重复使用原批次只会查回原工单，不会给同一轮次再派任务。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from app.store import store

# 可作为重审对象的方案状态。草稿/待确认尚未进入审核范围；确认后才进入。
ELIGIBLE_STATUSES = {"已确认", "待重审", "重审中"}

FILTER_ALIASES: dict[str, tuple[str, ...]] = {
    "plan_no": ("plan_no", "方案编号", "planNo", "plan_number"),
    "mineral": ("mineral", "矿种"),
    "assessment_year": ("assessment_year", "评估年", "assessmentYear"),
    "assessment_deadline": ("assessment_deadline", "原评估期限", "评估期限"),
    "deadline_from": ("deadline_from", "评估期限起", "原评估期限起"),
    "deadline_to": ("deadline_to", "评估期限止", "原评估期限止"),
    "due_only": ("due_only", "待重审", "仅待重审"),
    "status": ("status", "方案状态"),
    "round": ("round", "申请轮次", "轮次"),
    "submission_id": ("submission_id", "提交记录", "提交记录id"),
    "zone_no": ("zone_no", "矿区编号"),
}

SCOPE_SNAPSHOT = "snapshot"
SCOPE_LIVE = "live"
SCOPES = {SCOPE_SNAPSHOT, SCOPE_LIVE}

_ALIAS_TO_KEY = {
    alias.casefold(): key for key, aliases in FILTER_ALIASES.items() for alias in aliases
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS review_batches (
    batch_id TEXT PRIMARY KEY,
    filters TEXT NOT NULL,
    filter_hash TEXT NOT NULL,
    scope TEXT NOT NULL,
    as_of INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '复查中'
);
CREATE TABLE IF NOT EXISTS review_batch_candidates (
    batch_id TEXT NOT NULL,
    locator TEXT NOT NULL,
    plan_no TEXT NOT NULL,
    round_no INTEGER NOT NULL,
    submission_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY (batch_id, locator)
);
CREATE TABLE IF NOT EXISTS review_work_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_no TEXT NOT NULL UNIQUE,
    batch_id TEXT NOT NULL,
    locator TEXT NOT NULL UNIQUE,
    plan_no TEXT NOT NULL,
    round_no INTEGER NOT NULL,
    submission_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT '待复查',
    original_assessment TEXT,
    missing_materials TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS review_work_orders_batch ON review_work_orders(batch_id, id);
"""

_DATE_PATTERN = re.compile(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})")
_YEAR_PATTERN = re.compile(r"(?:19|20)\d{2}")
_LOCATOR_VERSION = "rv1"
_DEFAULT_SECRET = "mining-plan-review-locator-v1"
_ADHOC_BATCH = "ADHOC"


def _today() -> str:
    """可注入的“当前日期”，便于测试到期判定。"""
    override = os.environ.get("REVIEW_TODAY")
    if override:
        return override
    return date.today().isoformat()


def _connect() -> sqlite3.Connection:
    path = Path(store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


def _secret() -> bytes:
    return os.environ.get("REVIEW_LOCATOR_SECRET", _DEFAULT_SECRET).encode("utf-8")


def _sign(payload: str) -> str:
    return hmac.new(_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _encode_locator(plan_no: str, round_no: int, submission_id: int) -> str:
    payload = json.dumps(
        {"p": plan_no, "r": round_no, "i": submission_id},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
    return f"{_LOCATOR_VERSION}.{encoded}.{_sign(payload)[:24]}"


def _decode_locator(locator: str) -> dict[str, Any]:
    token = str(locator or "").strip()
    if not token:
        raise ValueError("缺少重审定位凭据")
    if token.startswith(_LOCATOR_VERSION + "."):
        parts = token.split(".")
        if len(parts) != 3:
            raise ValueError("重审定位凭据格式不正确")
        _, encoded, signature = parts
        try:
            payload = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
        except Exception as error:  # pragma: no cover - 仅异常路径
            raise ValueError("重审定位凭据无法解析") from error
        if not hmac.compare_digest(_sign(payload)[:24], signature):
            raise ValueError("重审定位凭据校验失败")
        data = json.loads(payload)
        return {"plan_no": str(data["p"]), "round": int(data["r"]), "submission_id": int(data["i"])}
    # 便于人工排查的可读形式：方案编号#轮次#提交记录id
    for pattern in (r"^(.*)#(\d+)#(\d+)$", r"^(.*):(\d+):(\d+)$"):
        match = re.match(pattern, token)
        if match:
            return {
                "plan_no": match.group(1),
                "round": int(match.group(2)),
                "submission_id": int(match.group(3)),
            }
    if token.isdigit():
        return {"plan_no": None, "round": None, "submission_id": int(token)}
    raise ValueError("无法识别的重审定位凭据")


_REQUIRED_PLAN = ("矿区编号", "方案编号", "开采方式", "设计产能", "设计年限", "编制单位")
_REQUIRED_RESERVE = ("矿种", "探明储量", "可采储量", "评估机构", "有效期")
_EMPTY_MARKERS = {"", "—", "-", "待确认", "待评估", "估算中", "待申请"}


def _parse_dates(text: str) -> list[date]:
    dates: list[date] = []
    for match in _DATE_PATTERN.finditer(str(text or "")):
        try:
            dates.append(date(int(match.group(1)), int(match.group(2)), int(match.group(3))))
        except ValueError:
            continue
    return dates


def _year_of(text: str) -> int | None:
    for match in _DATE_PATTERN.finditer(str(text or "")):
        return int(match.group(1))
    years = _YEAR_PATTERN.findall(str(text or ""))
    return int(years[0]) if years else None


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _has_value(value: Any) -> bool:
    return _text(value) not in _EMPTY_MARKERS


def normalize_filters(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """把中文/英文查询键归一为服务内部键，并丢弃空值。"""
    normalized: dict[str, Any] = {}
    for key, value in (raw or {}).items():
        target = _ALIAS_TO_KEY.get(str(key).strip().casefold())
        if target is None or value is None:
            continue
        if isinstance(value, (list, tuple)):
            value = value[-1] if value else None
            if value is None:
                continue
        if isinstance(value, bool):
            normalized[target] = value
            continue
        text = str(value).strip()
        if not text:
            continue
        if target in ("round", "submission_id"):
            try:
                normalized[target] = int(text)
            except ValueError:
                raise ValueError(f"「{key}」需要为整数") from None
        elif target == "due_only":
            normalized[target] = text.casefold() in {"1", "true", "yes", "是", "y"}
        elif target == "assessment_year":
            years = _YEAR_PATTERN.findall(text)
            normalized[target] = str(int(years[0])) if years else text
        else:
            normalized[target] = text.casefold()
    return normalized


def _filter_hash(filters: Mapping[str, Any]) -> str:
    canonical = json.dumps(dict(sorted(filters.items())), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _encode_cursor(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    body = base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")
    return f"rc1.{body}.{_sign(raw)[:16]}"


def _decode_cursor(cursor: str) -> dict[str, Any]:
    token = str(cursor or "").strip()
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "rc1":
        raise ValueError("分页游标格式不正确")
    encoded = parts[1]
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
    except Exception as error:  # pragma: no cover - 仅异常路径
        raise ValueError("分页游标无法解析") from error
    if not hmac.compare_digest(_sign(raw)[:16], parts[2]):
        raise ValueError("分页游标校验失败")
    return json.loads(raw)


def _plan_rows() -> list[dict[str, Any]]:
    return list(store.rows("plan"))


def _zone_index() -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for row in store.rows("zone"):
        key = _text(row.get("矿区编号"))
        if key:
            index.setdefault(key, row)
    return index


def _reserve_index() -> dict[str, list[dict[str, Any]]]:
    index: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in store.rows("reserve"):
        key = _text(row.get("矿区编号"))
        if key:
            index[key].append(row)
    return index


def _round_index(rows: list[dict[str, Any]]) -> dict[int, int]:
    """返回记录 id 到申请轮次的映射；没有显式轮次时按同编号的提交顺序推导。"""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        groups[_text(row.get("方案编号"))].append(row)
    rounds: dict[int, int] = {}
    for _plan_no, group in groups.items():
        ordered = sorted(group, key=lambda item: int(item.get("id", 0)))
        explicit = [
            item for item in ordered
            if _text(item.get("申请轮次") or item.get("轮次")) != ""
        ]
        if explicit:
            current = 0
            for item in ordered:
                value = _text(item.get("申请轮次") or item.get("轮次"))
                if value:
                    try:
                        current = int(value)
                    except ValueError:
                        current += 1
                else:
                    current += 1
                rounds[int(item["id"])] = max(current, 1)
        else:
            for position, item in enumerate(ordered, start=1):
                rounds[int(item["id"])] = position
    return rounds


def _pick_reserve(row: Mapping[str, Any], reserves: Mapping[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
    candidates = list(reserves.get(_text(row.get("矿区编号")), []))
    if not candidates:
        return None
    linked = row.get("储量评估id") or row.get("原评估记录id") or row.get("评估记录id")
    if linked is not None:
        for item in candidates:
            if str(item.get("id")) == str(linked):
                return item
    preferred = [item for item in candidates if item.get("status") == "已确认"]
    pool = preferred or candidates

    def sort_key(item: dict[str, Any]) -> tuple[str, int]:
        dates = _parse_dates(item.get("评估日期"))
        return (dates[0].isoformat() if dates else "", int(item.get("id", 0)))

    return max(pool, key=sort_key)


def _assessment(row: Mapping[str, Any], reserve: Mapping[str, Any] | None) -> dict[str, Any]:
    deadline_text = _text(row.get("原评估期限"))
    if not deadline_text and reserve is not None:
        deadline_text = _text(reserve.get("有效期"))
    dates = _parse_dates(deadline_text)
    deadline = max(dates).isoformat() if dates else None

    year_text = _text(row.get("评估年"))
    year = _year_of(year_text) if year_text else None
    if year is None and reserve is not None:
        year = _year_of(_text(reserve.get("评估日期")))
    if year is None and deadline:
        year = int(deadline[:4])

    today = date.fromisoformat(_today()[:10])
    if deadline is None:
        valid = False
        expired = False
    else:
        deadline_date = date.fromisoformat(deadline)
        valid = deadline_date >= today
        expired = deadline_date < today
    return {
        "assessment_year": year,
        "assessment_deadline": deadline,
        "assessment_date": _text((reserve or {}).get("评估日期")) or None,
        "deadline_text": deadline_text or None,
        "evidence_valid": valid,
        "evidence_expired": expired,
    }


def _missing_materials(
    row: Mapping[str, Any],
    reserve: Mapping[str, Any] | None,
    zone: Mapping[str, Any] | None,
    *,
    evidence_valid: bool = True,
) -> list[str]:
    missing: list[str] = []
    for field in _REQUIRED_PLAN:
        if not _has_value(row.get(field)):
            missing.append(field)
    if reserve is None:
        missing.extend(_REQUIRED_RESERVE)
    else:
        for field in _REQUIRED_RESERVE:
            if not _has_value(reserve.get(field)):
                missing.append(field)
        if not evidence_valid:
            missing.append("有效期内的储量评估报告")
    if zone is None:
        missing.append("矿区登记资料")
    return missing


class ReviewSearch:
    """方案重审检索：一次构造索引，供列表、详情、批次共用。"""

    def __init__(self, rows: list[dict[str, Any]] | None = None):
        self.rows = list(rows if rows is not None else _plan_rows())
        self.rounds = _round_index(self.rows)
        self.zones = _zone_index()
        self.reserves = _reserve_index()
        self.by_id = {int(row["id"]): row for row in self.rows}
        self.by_plan_no: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in self.rows:
            self.by_plan_no[_text(row.get("方案编号"))].append(row)

    def round_of(self, row: Mapping[str, Any]) -> int:
        return self.rounds.get(int(row["id"]), 1)

    def position(self, row: Mapping[str, Any]) -> tuple[int, str, int]:
        """总排序：申请轮次优先，其次方案编号，最后提交记录 id 兜底。"""
        return (self.round_of(row), _text(row.get("方案编号")), int(row["id"]))

    @staticmethod
    def status_of(row: Mapping[str, Any]) -> str:
        return _text(row.get("status"))

    def eligible(self, row: Mapping[str, Any]) -> bool:
        return self.status_of(row) in ELIGIBLE_STATUSES

    def mineral_of(self, row: Mapping[str, Any]) -> str:
        mineral = _text(row.get("矿种"))
        if mineral:
            return mineral
        zone = self.zones.get(_text(row.get("矿区编号")))
        if zone and _text(zone.get("矿种")):
            return _text(zone.get("矿种"))
        reserve = _pick_reserve(row, self.reserves)
        return _text((reserve or {}).get("矿种"))

    def item(self, row: Mapping[str, Any]) -> dict[str, Any]:
        plan_no = _text(row.get("方案编号"))
        round_no = self.round_of(row)
        submission_id = int(row["id"])
        reserve = _pick_reserve(row, self.reserves)
        assessment = _assessment(row, reserve)
        zone = self.zones.get(_text(row.get("矿区编号")))
        missing = _missing_materials(row, reserve, zone, evidence_valid=assessment["evidence_valid"])
        locator = _encode_locator(plan_no, round_no, submission_id)
        startable = not assessment["evidence_valid"]
        reason = None
        if startable:
            if assessment["evidence_expired"]:
                reason = "原评估期限已到期"
            elif reserve is None:
                reason = "缺少有效储量评估依据"
            else:
                reason = "原储量评估依据不完整"
        return {
            "locator": locator,
            "plan_no": plan_no,
            "round": round_no,
            "submission_id": submission_id,
            "zone_no": _text(row.get("矿区编号")),
            "mineral": self.mineral_of(row),
            "plan_status": self.status_of(row),
            "eligible": self.eligible(row),
            "assessment_year": assessment["assessment_year"],
            "assessment_deadline": assessment["assessment_deadline"],
            "assessment_date": assessment["assessment_date"],
            "evidence": {
                "reserve_id": reserve.get("id") if reserve else None,
                "reserve_status": _text((reserve or {}).get("status")) or None,
                "assessment_date": assessment["assessment_date"],
                "deadline": assessment["assessment_deadline"],
                "deadline_text": assessment["deadline_text"],
                "valid": assessment["evidence_valid"],
                "expired": assessment["evidence_expired"],
            },
            "evidence_valid": assessment["evidence_valid"],
            "evidence_expired": assessment["evidence_expired"],
            "due": startable,
            "re_review": {
                "startable": startable,
                "locator": locator,
                "reason": reason,
            },
            "missing_materials": missing,
            "reserve": reserve,
            "plan": {
                "id": submission_id,
                "status": self.status_of(row),
                "矿区编号": _text(row.get("矿区编号")),
                "方案编号": plan_no,
                "申请轮次": round_no,
                "开采方式": _text(row.get("开采方式")),
                "设计产能": _text(row.get("设计产能")),
                "设计年限": _text(row.get("设计年限")),
                "编制单位": _text(row.get("编制单位")),
                "审核状态": _text(row.get("审核状态")),
            },
            "zone": zone,
        }

    def matches(self, row: Mapping[str, Any], filters: Mapping[str, Any]) -> bool:
        if row is None or not self.eligible(row):
            return False
        plan_no = _text(row.get("方案编号")).casefold()
        mineral = self.mineral_of(row).casefold()
        assessment = _assessment(row, _pick_reserve(row, self.reserves))
        if "plan_no" in filters and filters["plan_no"] not in plan_no:
            return False
        if "mineral" in filters and filters["mineral"] not in mineral:
            return False
        if "zone_no" in filters and filters["zone_no"] not in _text(row.get("矿区编号")).casefold():
            return False
        if "assessment_year" in filters:
            if str(assessment["assessment_year"] or "") != filters["assessment_year"]:
                return False
        if "assessment_deadline" in filters:
            expected = filters["assessment_deadline"]
            deadline = assessment["assessment_deadline"] or ""
            if expected not in deadline.casefold():
                return False
        if "deadline_from" in filters:
            deadline = assessment["assessment_deadline"] or ""
            if not deadline or deadline < filters["deadline_from"]:
                return False
        if "deadline_to" in filters:
            deadline = assessment["assessment_deadline"] or ""
            if not deadline or deadline > filters["deadline_to"]:
                return False
        if "due_only" in filters and filters["due_only"]:
            if not (assessment["evidence_expired"] or not assessment["evidence_valid"]):
                return False
        if "status" in filters and filters["status"] != self.status_of(row).casefold():
            return False
        if "round" in filters and int(filters["round"]) != self.round_of(row):
            return False
        if "submission_id" in filters and int(filters["submission_id"]) != int(row["id"]):
            return False
        return True

    def filtered(self, filters: Mapping[str, Any], as_of: int | None = None) -> list[dict[str, Any]]:
        rows = [
            row for row in self.rows
            if (as_of is None or int(row["id"]) <= as_of) and self.matches(row, filters)
        ]
        return sorted(rows, key=self.position)

    def resolve(self, locator: str) -> tuple[dict[str, Any] | None, int | None]:
        """按定位凭据找回记录。到期/依据缺失不影响定位。"""
        decoded = _decode_locator(locator)
        submission_id = decoded.get("submission_id")
        plan_no = decoded.get("plan_no")
        round_no = decoded.get("round")
        if submission_id is not None:
            row = self.by_id.get(int(submission_id))
            if row is not None:
                if plan_no is not None and _text(row.get("方案编号")) != plan_no:
                    return None, submission_id
                if round_no is not None and self.round_of(row) != round_no:
                    return None, submission_id
                return row, submission_id
        if plan_no is not None and round_no is not None:
            candidates = [
                row for row in self.by_plan_no.get(plan_no, [])
                if self.round_of(row) == round_no
            ]
            if candidates:
                return max(candidates, key=lambda row: int(row["id"])), submission_id
        return None, submission_id


# --------------------------------------------------------------------------- #
# 普通检索（游标/页码）
# --------------------------------------------------------------------------- #


def _selected(index: ReviewSearch, selected: str | None) -> dict[str, Any] | None:
    if not selected:
        return None
    row, missing_id = index.resolve(selected)
    if row is not None:
        return index.item(row)
    if missing_id is not None:
        return {"locator": selected, "submission_id": missing_id, "missing": True}
    return {"locator": selected, "missing": True}


def _page_rows(
    index: ReviewSearch,
    scoped: list[dict[str, Any]],
    *,
    cursor_data: Mapping[str, Any] | None,
    limit: int,
    page: int,
    scope: str,
    filters: Mapping[str, Any],
    as_of: int | None,
) -> tuple[list[dict[str, Any]], str | None]:
    """返回本页记录与下一页游标。

    游标采用键集定位：以 (申请轮次, 方案编号, 提交记录 id) 为锚点，新插入的轮次
    无论落在哪个排序位置都不会让已经出现的对象重复。
    """
    if cursor_data:
        after = (
            int(cursor_data.get("r")),
            str(cursor_data.get("p", "")),
            int(cursor_data.get("i")),
        )
        scoped = [row for row in scoped if index.position(row) > after]
        start = 0
    else:
        start = (page - 1) * limit
    window = scoped[start:start + limit]
    next_cursor = None
    if start + limit < len(scoped) and window:
        last = window[-1]
        round_no, plan_no, submission_id = index.position(last)
        next_cursor = _encode_cursor({
            "f": _filter_hash(filters),
            "s": scope,
            "a": as_of,
            "p": plan_no,
            "r": round_no,
            "i": submission_id,
            "fl": dict(filters),
        })
    return window, next_cursor


def _resolve_request_filters(
    raw_filters: Mapping[str, Any] | None,
    cursor_data: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """处理“翻页只带游标、不再重复筛选条件”的调用方式。

    游标里带一份签名过的筛选条件；调用方未重新传筛选时直接沿用，避免因为下一
    页忘记带条件而无法定位已选中的方案。
    """
    supplied = normalize_filters(raw_filters)
    if cursor_data and not supplied:
        embedded = cursor_data.get("fl")
        if isinstance(embedded, Mapping):
            supplied = normalize_filters(embedded)
    return supplied


def search_plans(
    raw_filters: Mapping[str, Any] | None = None,
    *,
    cursor: str | None = None,
    limit: int = 20,
    page: int = 1,
    scope: str = SCOPE_SNAPSHOT,
    selected: str | None = None,
) -> dict[str, Any]:
    limit = max(1, min(int(limit), 200))
    page = max(1, int(page))
    if scope not in SCOPES:
        raise ValueError("scope 只能是 snapshot 或 live")

    cursor_data = _decode_cursor(cursor) if cursor else None
    filters = _resolve_request_filters(raw_filters, cursor_data)
    if cursor_data:
        if cursor_data.get("f") != _filter_hash(filters):
            raise ValueError("游标对应的筛选条件与本次查询不一致，请重新检索")
        if cursor_data.get("s") != scope:
            raise ValueError("游标对应的范围口径与本次查询不一致，请重新检索")
        as_of = cursor_data.get("a")
    else:
        as_of = None
        if scope == SCOPE_SNAPSHOT:
            as_of = max((int(row["id"]) for row in _plan_rows()), default=0)

    index = ReviewSearch()
    scoped = index.filtered(filters, as_of=as_of)
    total = len(scoped)
    window, next_cursor = _page_rows(
        index, scoped, cursor_data=cursor_data, limit=limit, page=page,
        scope=scope, filters=filters, as_of=as_of,
    )
    return {
        "items": [index.item(row) for row in window],
        "total": total,
        "page": 1 if cursor_data else page,
        "size": limit,
        "scope": scope,
        "as_of": as_of,
        "filters": filters,
        "next_cursor": next_cursor,
        "selected": _selected(index, selected),
    }


def get_plan(locator: str) -> dict[str, Any]:
    index = ReviewSearch()
    row, submission_id = index.resolve(locator)
    if row is None:
        if submission_id is not None and submission_id in index.by_id:
            raise ValueError("重审定位凭据与记录轮次不匹配")
        raise LookupError("方案提交轮次不存在")
    item = index.item(row)
    if not item["eligible"]:
        item["re_review"] = {"startable": False, "locator": item["locator"], "reason": "该轮次尚未确认"}
    return item


# --------------------------------------------------------------------------- #
# 复查批次与工单
# --------------------------------------------------------------------------- #


def _work_order_span(orders: list[Mapping[str, Any]]) -> dict[str, Any]:
    """受理结果的分页信息：无论翻到哪一页，都能从这里继续。"""
    return {
        "item_count": len(orders),
        "next_cursor": None,
        "first_locator": orders[0]["locator"] if orders else None,
        "last_locator": orders[-1]["locator"] if orders else None,
    }


def _work_order_no(locator: str) -> str:
    digest = hashlib.sha256(locator.encode("utf-8")).hexdigest()[:12].upper()
    return f"WO-{digest}"


def _assessment_snapshot(item: Mapping[str, Any]) -> dict[str, Any]:
    """该轮次的“原评估”快照，供储量评估端继续审核。"""
    reserve = item.get("reserve") or {}
    return {
        "locator": item["locator"],
        "plan_no": item["plan_no"],
        "round": item["round"],
        "submission_id": item["submission_id"],
        "mineral": item["mineral"],
        "reserve_id": reserve.get("id"),
        "reserve_status": reserve.get("status"),
        "assessment_date": reserve.get("评估日期"),
        "deadline": reserve.get("有效期"),
        "探明储量": reserve.get("探明储量"),
        "可采储量": reserve.get("可采储量"),
        "评估机构": reserve.get("评估机构"),
        "valid": item["evidence_valid"],
        "expired": item["evidence_expired"],
        "missing_materials": list(item["missing_materials"]),
    }


def _work_order_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "work_order_no": row["work_order_no"],
        "batch_id": row["batch_id"],
        "locator": row["locator"],
        "plan_no": row["plan_no"],
        "round": row["round_no"],
        "submission_id": row["submission_id"],
        "status": row["status"],
        "original_assessment": json.loads(row["original_assessment"] or "{}"),
        "missing_materials": json.loads(row["missing_materials"] or "[]"),
        "created_at": row["created_at"],
    }


def _insert_work_order(
    conn: sqlite3.Connection,
    *,
    batch_id: str,
    item: Mapping[str, Any],
) -> tuple[dict[str, Any], bool]:
    locator = item["locator"]
    existing = conn.execute(
        "SELECT * FROM review_work_orders WHERE locator=?", (locator,)
    ).fetchone()
    if existing is not None:
        return _work_order_row(existing), False
    snapshot = _assessment_snapshot(item)
    try:
        conn.execute(
            "INSERT INTO review_work_orders"
            "(work_order_no,batch_id,locator,plan_no,round_no,submission_id,status,"
            "original_assessment,missing_materials,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                _work_order_no(locator), batch_id, locator, item["plan_no"],
                item["round"], item["submission_id"], "待复查",
                json.dumps(snapshot, ensure_ascii=False),
                json.dumps(list(item["missing_materials"]), ensure_ascii=False),
                _today(),
            ),
        )
    except sqlite3.IntegrityError:
        # 另一个请求刚为同一轮次创建了工单：回查即可，不重复派发。
        row = conn.execute(
            "SELECT * FROM review_work_orders WHERE locator=?", (locator,)
        ).fetchone()
        if row is not None:
            return _work_order_row(row), False
        raise
    row = conn.execute(
        "SELECT * FROM review_work_orders WHERE locator=?", (locator,)
    ).fetchone()
    return _work_order_row(row), True


def _batch_row(conn: sqlite3.Connection, batch_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM review_batches WHERE batch_id=?", (batch_id,)
    ).fetchone()
    if row is None:
        return None
    return {
        "batch_id": row["batch_id"],
        "filters": json.loads(row["filters"]),
        "filter_hash": row["filter_hash"],
        "scope": row["scope"],
        "as_of": row["as_of"],
        "created_at": row["created_at"],
        "status": row["status"],
    }


def _candidate_locators(conn: sqlite3.Connection, batch_id: str) -> list[str]:
    return [
        row["locator"]
        for row in conn.execute(
            "SELECT locator FROM review_batch_candidates WHERE batch_id=? ORDER BY seq",
            (batch_id,),
        )
    ]


def create_batch(
    raw_filters: Mapping[str, Any] | None = None,
    *,
    scope: str = SCOPE_SNAPSHOT,
    limit: int = 20,
    selected: str | None = None,
) -> dict[str, Any]:
    filters = normalize_filters(raw_filters)
    if scope not in SCOPES:
        raise ValueError("scope 只能是 snapshot 或 live")
    index = ReviewSearch()
    as_of = max((int(row["id"]) for row in index.rows), default=0)
    batch_id = f"BATCH-{_today().replace('-', '')}-{uuid4().hex[:8].upper()}"
    created_at = _today()
    rows = index.filtered(filters, as_of=as_of if scope == SCOPE_SNAPSHOT else None)
    with closing(_connect()) as conn, conn:
        conn.execute(
            "INSERT INTO review_batches"
            "(batch_id,filters,filter_hash,scope,as_of,created_at,status) "
            "VALUES (?,?,?,?,?,?,'复查中')",
            (
                batch_id, json.dumps(filters, ensure_ascii=False), _filter_hash(filters),
                scope, as_of, created_at,
            ),
        )
        for seq, row in enumerate(rows):
            item = index.item(row)
            conn.execute(
                "INSERT OR IGNORE INTO review_batch_candidates"
                "(batch_id,locator,plan_no,round_no,submission_id,seq) VALUES (?,?,?,?,?,?)",
                (
                    batch_id, item["locator"], item["plan_no"], item["round"],
                    item["submission_id"], seq,
                ),
            )
    page = batch_page(batch_id, limit=limit, selected=selected)
    page["created"] = True
    page["filters"] = filters
    page["note"] = (
        "本批次按启动时的检索范围办理；启动后新确认的轮次不会补入，可留待下一轮复查。"
        if scope == SCOPE_SNAPSHOT
        else "本批次按受理时仍然符合原检索范围的轮次办理，启动后新确认的轮次会补入本批次。"
    )
    return page


def _work_order_map(conn: sqlite3.Connection, batch_id: str) -> dict[str, dict[str, Any]]:
    """按定位凭据索引本批次已经成功的工单，供翻页时回查。"""
    rows = conn.execute(
        "SELECT * FROM review_work_orders WHERE batch_id=? ORDER BY id", (batch_id,)
    ).fetchall()
    return {row["locator"]: _work_order_row(row) for row in rows}


def _attach_order(item: dict[str, Any], order: Mapping[str, Any] | None) -> dict[str, Any]:
    """把本批次已成功的工单挂回翻页结果，避免中断后重复派发。"""
    item = dict(item)
    item["work_order"] = dict(order) if order else None
    item["accepted"] = order is not None
    return item


def _item_with_order(
    index: ReviewSearch,
    locator: str,
    order: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    row, _missing = index.resolve(locator)
    if row is None:
        return None
    return _attach_order(index.item(row), order)


def batch_page(
    batch_id: str,
    *,
    cursor: str | None = None,
    limit: int = 20,
    page_no: int = 1,
    selected: str | None = None,
) -> dict[str, Any]:
    with closing(_connect()) as conn:
        batch = _batch_row(conn, batch_id)
        orders = _work_order_map(conn, batch_id) if batch is not None else {}
        locators = (
            _candidate_locators(conn, batch_id)
            if batch is not None and batch["scope"] == SCOPE_SNAPSHOT else []
        )
    if batch is None:
        raise LookupError("办理批次不存在")
    limit = max(1, min(int(limit), 200))
    page_no = max(1, int(page_no))
    cursor_data = _decode_cursor(cursor) if cursor else None
    index = ReviewSearch()

    if batch["scope"] == SCOPE_SNAPSHOT:
        # 以启动时固定的候选集合为准，新确认/新插入的轮次不改变本批次范围。
        total = len(locators)
        if cursor_data:
            if cursor_data.get("b") != batch_id:
                raise ValueError("游标不属于该办理批次")
            after_seq = int(cursor_data.get("q"))
            rows = [
                (seq, locator) for seq, locator in enumerate(locators)
                if seq > after_seq
            ]
            start = 0
        else:
            rows = list(enumerate(locators))
            start = (page_no - 1) * limit
        window = rows[start:start + limit]
        items = []
        for _seq, locator in window:
            item = _item_with_order(index, locator, orders.get(locator))
            if item is not None:
                items.append(item)
        next_cursor = None
        if start + limit < len(rows) and window:
            next_cursor = _encode_cursor({
                "b": batch_id,
                "s": SCOPE_SNAPSHOT,
                "q": window[-1][0],
            })
        return {
            "items": items,
            "total": total,
            "page": 1 if cursor_data else page_no,
            "size": limit,
            "scope": SCOPE_SNAPSHOT,
            "as_of": batch["as_of"],
            "batch_id": batch_id,
            "filters": batch["filters"],
            "batch": batch,
            "next_cursor": next_cursor,
            "selected": _selected(index, selected),
            "note": "本批次以启动时的范围为准；启动后新符合的轮次留待下一轮复查。",
        }

    filters = batch["filters"]
    scoped = index.filtered(filters, as_of=None)
    total = len(scoped)
    window, next_cursor = _page_rows(
        index, scoped, cursor_data=cursor_data, limit=limit, page=page_no,
        scope=SCOPE_LIVE, filters=filters, as_of=None,
    )
    items = []
    for row in window:
        item = index.item(row)
        item = _attach_order(item, orders.get(item["locator"]))
        items.append(item)
    return {
        "items": items,
        "total": total,
        "page": 1 if cursor_data else page_no,
        "size": limit,
        "scope": SCOPE_LIVE,
        "as_of": None,
        "batch_id": batch_id,
        "filters": filters,
        "batch": batch,
        "next_cursor": next_cursor,
        "selected": _selected(index, selected),
        "note": "本批次按受理时仍然符合原检索范围的轮次办理；新符合的轮次会补入本批次。",
    }


def _verify_batch_filters(batch: Mapping[str, Any], raw_filters: Mapping[str, Any] | None) -> None:
    if raw_filters is None:
        return
    filters = normalize_filters(raw_filters)
    if _filter_hash(filters) != batch["filter_hash"]:
        raise ValueError("提交的原筛选条件与该办理批次不一致")


def accept_batch(
    batch_id: str,
    *,
    raw_filters: Mapping[str, Any] | None = None,
    locator: str | None = None,
) -> dict[str, Any]:
    """按批次号受理复查；只提交批次号、原筛选和启动动作即可。

    重复调用幂等：已成功的工单原样返回，不会给同一轮次再派任务。
    """
    with closing(_connect()) as conn:
        batch = _batch_row(conn, batch_id)
        if batch is None:
            raise LookupError("办理批次不存在")
        _verify_batch_filters(batch, raw_filters)
        index = ReviewSearch()
        items: list[dict[str, Any]] = []
        if batch["scope"] == SCOPE_SNAPSHOT:
            locators = _candidate_locators(conn, batch_id)
            for candidate in locators:
                if locator is not None and candidate != locator:
                    continue
                row, _missing = index.resolve(candidate)
                if row is not None:
                    items.append(index.item(row))
            if locator is not None and not items:
                raise LookupError("该轮次不在本办理批次的启动范围内")
        else:
            if locator is not None:
                row, _missing = index.resolve(locator)
                if row is None:
                    raise LookupError("方案提交轮次不存在")
                if not index.matches(row, batch["filters"]):
                    raise ValueError("该轮次不符合本办理批次的检索条件")
                items = [index.item(row)]
            else:
                items = [index.item(row) for row in index.filtered(batch["filters"])]

    work_orders: list[dict[str, Any]] = []
    created = 0
    existing = 0
    with closing(_connect()) as conn, conn:
        for item in items:
            order, is_new = _insert_work_order(conn, batch_id=batch_id, item=item)
            work_orders.append(order)
            if is_new:
                created += 1
            else:
                existing += 1
        conn.execute(
            "UPDATE review_batches SET status=? WHERE batch_id=?", ("已受理", batch_id)
        )
    return {
        "ok": True,
        "batch_id": batch_id,
        "scope": batch["scope"],
        "filters": batch["filters"],
        "work_orders": work_orders,
        "created": created,
        "existing": existing,
        "total": len(work_orders),
        **_work_order_span(work_orders),
        "message": (
            f"复查批次已受理：新建 {created} 份工单，复用 {existing} 份工单"
            if created or existing else "复查批次已受理：本批次没有符合条件的轮次"
        ),
    }


def accept_locator(locator: str, *, batch_id: str | None = None) -> dict[str, Any]:
    """按重审定位凭据受理单个轮次，返回原评估与继续审核所缺材料。"""
    index = ReviewSearch()
    row, _missing = index.resolve(locator)
    if row is None:
        raise LookupError("方案提交轮次不存在")
    item = index.item(row)
    if not item["eligible"]:
        raise ValueError("该轮次尚未确认，不能受理复查")
    if batch_id:
        with closing(_connect()) as conn:
            batch = _batch_row(conn, batch_id)
            if batch is None:
                raise LookupError("办理批次不存在")
            if batch["scope"] == SCOPE_SNAPSHOT:
                if locator not in _candidate_locators(conn, batch_id):
                    raise ValueError("该轮次不在本办理批次的启动范围内")
            elif not index.matches(row, batch["filters"]):
                raise ValueError("该轮次不符合本办理批次的检索条件")
    with closing(_connect()) as conn, conn:
        order, is_new = _insert_work_order(
            conn, batch_id=batch_id or _ADHOC_BATCH, item=item
        )
    return {
        "ok": True,
        "created": is_new,
        "work_order": order,
        "original_assessment": order["original_assessment"],
        "missing_materials": order["missing_materials"],
    }


def list_work_orders(*, batch_id: str | None = None, locator: str | None = None) -> dict[str, Any]:
    with closing(_connect()) as conn:
        if batch_id is not None:
            rows = conn.execute(
                "SELECT * FROM review_work_orders WHERE batch_id=? ORDER BY id",
                (batch_id,),
            ).fetchall()
        elif locator is not None:
            rows = conn.execute(
                "SELECT * FROM review_work_orders WHERE locator=? ORDER BY id",
                (locator,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM review_work_orders ORDER BY id DESC LIMIT 200"
            ).fetchall()
    return {"items": [_work_order_row(row) for row in rows], "total": len(rows)}


def get_work_order(work_order_no: str) -> dict[str, Any]:
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM review_work_orders WHERE work_order_no=?", (work_order_no,)
        ).fetchone()
    if row is None:
        raise LookupError("复查工单不存在")
    return _work_order_row(row)


# --------------------------------------------------------------------------- #
# 轮次登记与依据期限维护（便于补报轮次、重设原评估期限）
# --------------------------------------------------------------------------- #

_SUBMISSION_REQUIRED = ("矿区编号", "方案编号", "开采方式")


def _next_round(rows: list[dict[str, Any]], plan_no: str) -> int:
    rounds = _round_index(rows)
    existing = max(
        (rounds[int(row["id"])] for row in rows if _text(row.get("方案编号")) == plan_no),
        default=0,
    )
    return existing + 1


def create_submission(
    values: Mapping[str, Any],
    *,
    confirm: bool = False,
) -> dict[str, Any]:
    """登记一个新的方案提交轮次。

    轮次缺省时取同编号现有轮次的最大值 +1；补报轮次与首轮在定位上互不混淆。
    """
    missing = [field for field in _SUBMISSION_REQUIRED if not _text(values.get(field))]
    if missing:
        raise ValueError(f"缺少必填字段：{'、'.join(missing)}")
    plan_no = _text(values.get("方案编号"))
    with store.edit("plan"):
        rows = store.rows("plan")
        explicit = values.get("申请轮次") or values.get("轮次")
        try:
            round_no = int(explicit) if explicit not in (None, "") else _next_round(rows, plan_no)
        except ValueError:
            raise ValueError("申请轮次需要为整数") from None
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        for key, value in values.items():
            if key in ("id", "status", "pending", "abnormal"):
                continue
            if value is not None and _text(value) != "":
                entry[key] = value
        entry["申请轮次"] = round_no
        entry["status"] = "已确认" if confirm else "草稿"
        entry["pending"] = not confirm
        entry["abnormal"] = False
        rows.append(entry)
    index = ReviewSearch()
    row = index.by_id.get(entry["id"])
    if row is None:
        raise LookupError("提交轮次登记失败")
    item = index.item(row)
    if not item["eligible"]:
        item["re_review"] = {
            "startable": False,
            "locator": item["locator"],
            "reason": "该轮次尚未确认，确认后才可送储量复评",
        }
    return item


def update_assessment(
    locator: str,
    *,
    assessment_year: Any = None,
    assessment_deadline: Any = None,
    mineral: Any = None,
    plan_status: Any = None,
) -> dict[str, Any]:
    """维护某轮次的引用评估信息；到期后该轮次仍可按定位凭据找到。"""
    index = ReviewSearch()
    row, _missing = index.resolve(locator)
    if row is None:
        raise LookupError("方案提交轮次不存在")
    submission_id = int(row["id"])
    with store.edit("plan"):
        rows = store.rows("plan")
        target = next((item for item in rows if int(item.get("id", -1)) == submission_id), None)
        if target is None:
            raise LookupError("方案提交轮次不存在")
        if assessment_year is not None:
            target["评估年"] = _text(assessment_year)
        if assessment_deadline is not None:
            target["原评估期限"] = _text(assessment_deadline)
        if mineral is not None:
            target["矿种"] = _text(mineral)
        if plan_status is not None:
            target["status"] = _text(plan_status)
    index = ReviewSearch()
    return index.item(index.by_id[submission_id])
