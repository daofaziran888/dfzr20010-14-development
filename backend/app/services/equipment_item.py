"""单件器材台账领域服务：每件器材独立编号、独立核验。

只有「来源=仓库」且「核验状态=已核验」的单件才能作为仓库库存参与器材调拨；
场地自带的器材即使已核验也不属于仓库库存，不能被调拨单占用。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class EquipmentItemService(BaseModuleService):
    MODULE = "equipment_item"
    ENTITY = "单件器材"
    OPERATION_TERM = "单件核验"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "器材编号", "器材名称", "器材型号", "来源", "核验状态",
        "归属场地", "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["器材编号", "器材名称", "器材型号", "来源", "核验状态"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"单件核验": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _cross_create_validate(self, values: dict[str, Any]) -> str | None:
        serial = (values.get("器材编号") or "").strip()
        if serial:
            exists = any(
                (row.get("器材编号") or "").strip() == serial
                for row in store.rows(self.MODULE)
            )
            if exists:
                return f"器材编号「{serial}」已登记，不能重复建账"
        source = (values.get("来源") or "").strip()
        if source and source not in ("仓库", "场地自带"):
            return "器材来源只能是「仓库」或「场地自带」"
        return None

    def _cross_action_post(self, entry_id: int, action: str, entry: dict[str, Any],
                           old_status: str) -> None:
        """核验通过后把单件标记为已核验；撤回后恢复待核验，库存随即释放。"""
        if action == "单件核验":
            entry["核验状态"] = "已核验"
        elif action == "撤回记录":
            entry["核验状态"] = "待核验"
