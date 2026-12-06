"""模块服务基类：共享查询、登记、动作和统计骨架，业务差异留在各模块文件。"""
from __future__ import annotations

from typing import Any

from app.schemas import PageResult
from app.store import store


def _decode_page_cursor(cursor: str) -> dict[str, Any]:
    """通用模块的键集游标：记录 id 升序，翻页后不会因插入/改状态而重复。"""
    import base64
    import binascii

    parts = str(cursor or "").split(".")
    if len(parts) != 2 or parts[0] != "pi1":
        raise ValueError("分页游标格式不正确")
    try:
        raw = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)).decode()
    except (binascii.Error, UnicodeDecodeError) as error:
        raise ValueError("分页游标无法解析") from error
    return {"after": int(raw)}


def _encode_page_cursor(after: int) -> str:
    import base64

    raw = str(int(after)).encode()
    return "pi1." + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


class BaseModuleService:
    MODULE = ""
    ENTITY = ""
    LIST_FIELDS: list[str] = []
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER: list[str] = []
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []
    ACTION_HOLD = None
    SORT_FIELDS: list[str] = ["id"]
    FILTER_FIELDS: list[str] | None = None

    def extract_filters(self, params) -> dict[str, str]:
        allowed = self.FILTER_FIELDS if self.FILTER_FIELDS is not None else self.LIST_FIELDS
        return {
            key: value.strip()
            for key, value in params.items()
            if key in allowed and value.strip()
        }

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
        cursor: str | None = None,
        selected: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        items, total, _next_cursor = self.page_entries(
            filters=filters, keyword=keyword, status=status, page=page, size=size,
            cursor=cursor, selected=selected,
        )
        return items, total

    def page_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
        cursor: str | None = None,
        selected: str | None = None,
    ) -> tuple[list[dict[str, Any]], int, str | None]:
        rows = list(store.rows(self.MODULE))
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [
                    row for row in rows
                    if expected.casefold() in str(row.get(field, "")).casefold()
                ]
        if keyword and self.LIST_FIELDS:
            field = self.LIST_FIELDS[0]
            rows = [row for row in rows if keyword.casefold() in str(row.get(field, "")).casefold()]
        if status:
            rows = [row for row in rows if row.get("status") == status]
        rows = self.sort_rows(rows)
        total = len(rows)
        if cursor:
            after = _decode_page_cursor(cursor).get("after", 0)
            rows = [row for row in rows if int(row.get("id", 0)) > after]
            start = 0
        else:
            start = (page - 1) * size
        window = rows[start:start + size]
        next_cursor = None
        if start + size < len(rows) and window:
            next_cursor = _encode_page_cursor(int(window[-1].get("id", 0)))
        return window, total, next_cursor

    def sort_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """稳定的服务端排序；同值时以记录 id 兜底，避免翻页重复。"""
        if len(self.SORT_FIELDS) == 1 and self.SORT_FIELDS[0] == "id":
            return sorted(rows, key=lambda row: int(row.get("id", 0)))
        return sorted(
            rows,
            key=lambda row: [str(row.get(field, "")) for field in self.SORT_FIELDS]
            + [int(row.get("id", 0))],
        )

    def row_position(self, row: dict[str, Any]) -> int:
        return int(row.get("id", 0))

    def cursor_for(self, items: list[dict[str, Any]]) -> str | None:
        if not items:
            return None
        return _encode_page_cursor(self.row_position(items[-1]))

    def decorate_page(
        self,
        result: PageResult,
        *,
        filters: dict[str, Any] | None = None,
        selected: str | None = None,
        next_cursor: str | None = None,
    ) -> PageResult:
        result.next_cursor = (
            next_cursor if next_cursor is not None else self.cursor_for(list(result.items))
        )
        result.filters = dict(filters or {})
        if selected:
            entry = self.get_entry(int(selected)) if str(selected).isdigit() else None
            result.selected = entry
        return result

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return store.find(self.MODULE, entry_id)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        with store.edit(self.MODULE):
            return self._create_entry(values)

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            return self._run_action(entry_id, action)

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        hold = self.ACTION_HOLD
        if hold and action == hold['action']:
            field = hold['match_field']
            if not entry.get(field):
                return None, f"缺少{field}，无法核验"
            if any(row.get(field) == entry[field] and row['status'] == hold['source_status']
                   for row in store.rows(hold['source'])):
                return None, hold['message']
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    def domain_snapshot(self) -> dict[str, Any]:
        """返回本模块的状态统计与业务对象，供其他模块读取。"""
        rows = store.rows(self.MODULE)
        by_status = {
            status: sum(1 for row in rows if row.get("status") == status)
            for status in self.STATUS_ORDER
        }
        return {
            "module": self.MODULE,
            "entity": self.ENTITY,
            "artifact": f"{self.ENTITY}状态记录",
            "count": len(rows),
            "by_status": by_status,
            "abnormal": sum(1 for row in rows if row.get("abnormal")),
        }
