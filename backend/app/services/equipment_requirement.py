"""场次器材清单领域服务：记录每个场次要求的器材型号与数量。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class EquipmentRequirementService(BaseModuleService):
    MODULE = "equipment_requirement"
    ENTITY = "场次器材清单"
    OPERATION_TERM = "登记清单"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "场次ID", "器材名称", "器材型号", "需求数量",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["场次ID", "器材名称", "器材型号", "需求数量"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记清单": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _cross_create_validate(self, values: dict[str, Any]) -> str | None:
        slot_id_raw = (values.get("场次ID") or "").strip()
        if slot_id_raw:
            try:
                slot_id = int(slot_id_raw)
            except (TypeError, ValueError):
                return f"场次ID「{slot_id_raw}」不是有效数字"
            if store.find("match_slot", slot_id) is None:
                return f"场次 {slot_id} 不存在，无法登记器材清单"
        qty_raw = (values.get("需求数量") or "").strip()
        if qty_raw:
            try:
                if int(qty_raw) <= 0:
                    return "需求数量必须大于 0"
            except (TypeError, ValueError):
                return f"需求数量「{qty_raw}」不是有效数字"
        return None
