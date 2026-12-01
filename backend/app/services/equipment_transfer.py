"""器材调拨单领域服务：从场次器材清单批量办理调拨，支撑赛程发布查验。

业务规则：
- 调拨只能占用「来源=仓库、核验状态=已核验、型号与清单一致」的单件器材；
  场地自带的计时器即使已核验也不计入仓库库存。
- 同一次提交可包含多个场次（整组调拨单），事务内统一占用库存；
  场次调拨总数不能超过已核验的实际库存，同一器材编号不能重复分到两个场地。
- 调拨单号幂等：失败后用原单号重投返回原单，不会重复占用器材。
- 释放后可通过原单号查到本次入库保留（仍被其他调拨单占用）与已释放的器材编号。
- 场次发布前必须存在覆盖该场次且齐套的有效调拨单；发布后调拨单转为已占用，
  实际调拨数量长期保留，缺件时可从场次查到应等待补货还是重新申请。
"""
from __future__ import annotations

from typing import Any

from app.store import store


class EquipmentTransferService:
    MODULE = "equipment_transfer"
    ENTITY = "器材调拨单"

    PARTIAL = "已提交/部分调拨"
    COMPLETE = "已提交/已齐套"
    WAITING = "已释放/等待补货"
    REAPPLY = "已释放/重新申请"
    PUBLISHED = "已发布/已占用"

    #: 释放态调拨单不再占用库存
    RELEASED_STATUSES = (WAITING, REAPPLY)
    #: 仍占用库存的状态
    HOLDING_STATUSES = (PARTIAL, COMPLETE, PUBLISHED)

    POLICIES = ("等待补货", "重新申请")

    # ------------------------------------------------------------------ 查询
    def list_orders(self) -> list[dict[str, Any]]:
        return list(store.cross_read(self.MODULE))

    def get_order(self, transfer_no: str) -> dict[str, Any] | None:
        transfer_no = (transfer_no or "").strip()
        return next(
            (o for o in store.rows(self.MODULE)
             if (o.get("调拨单号") or "").strip() == transfer_no),
            None,
        )

    def _requirements_for_slot(self, slot_id: int) -> list[dict[str, Any]]:
        return [
            r for r in store.cross_read("equipment_requirement")
            if self._as_int(r.get("场次ID")) == slot_id
            and r.get("status") == "已确认"
        ]

    def _held_serials(self) -> set[str]:
        """所有未释放调拨单当前占用的器材编号（含已发布占用）。"""
        held: set[str] = set()
        for order in store.rows(self.MODULE):
            if order.get("调拨状态") in self.RELEASED_STATUSES:
                continue
            for line in order.get("调拨明细", []):
                for item in line.get("器材明细", []):
                    held.update(item.get("器材编号", []))
        return held

    @staticmethod
    def _as_int(value: Any) -> int | None:
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return None

    def _candidate_items(
        self, name: str, model: str, held: set[str]
    ) -> list[dict[str, Any]]:
        """可参与调拨的仓库库存：已核验、型号匹配、未被其他调拨单占用。"""
        return [
            item for item in store.cross_read("equipment_item")
            if item.get("来源") == "仓库"
            and item.get("核验状态") == "已核验"
            and item.get("status") == "已确认"
            and (item.get("器材名称") or "").strip() == name.strip()
            and (item.get("器材型号") or "").strip() == model.strip()
            and (item.get("器材编号") or "").strip() not in held
        ]

    # --------------------------------------------------------------- 提交调拨
    def submit_transfer(
        self,
        *,
        transfer_no: str,
        operator: str,
        slot_ids: list[int],
        shortage_policy: str = "等待补货",
        remark: str = "",
    ) -> dict[str, Any]:
        transfer_no = (transfer_no or "").strip()
        operator = (operator or "").strip()
        if not transfer_no:
            raise ValueError("调拨单号不能为空")
        if not operator:
            raise ValueError("调拨人不能为空")
        if shortage_policy not in self.POLICIES:
            raise ValueError(f"缺件处理方式只能是：{'、'.join(self.POLICIES)}")

        normalized_ids: list[int] = []
        for raw in slot_ids or []:
            slot_id = self._as_int(raw)
            if slot_id is None:
                raise ValueError(f"场次ID「{raw}」不是有效数字")
            if slot_id not in normalized_ids:
                normalized_ids.append(slot_id)
        if not normalized_ids:
            raise ValueError("至少选择一个场次才能办理调拨")

        with store.edit(self.MODULE):
            # 幂等：原单号重投直接返回原记录，不重复占用库存
            existing = self.get_order(transfer_no)
            if existing is not None:
                return existing

            orders = store.rows(self.MODULE)
            # 同一场次不允许被两张有效调拨单重复办理（释放后可重新申请）
            for other in orders:
                if other.get("调拨状态") in self.RELEASED_STATUSES:
                    continue
                overlap = sorted(set(normalized_ids) & set(other.get("场次IDs", [])))
                if overlap:
                    raise ValueError(
                        f"场次 {', '.join(map(str, overlap))} 已在调拨单"
                        f"「{other.get('调拨单号')}」中办理，不能重复调拨"
                    )

            slots = store.cross_read("match_slot")
            requirements = store.cross_read("equipment_requirement")
            held = self._held_serials()
            lines: list[dict[str, Any]] = []
            total_requested = 0
            total_allocated = 0

            for slot_id in normalized_ids:
                slot = next((s for s in slots if s.get("id") == slot_id), None)
                if slot is None:
                    raise ValueError(f"场次 {slot_id} 不存在，无法办理调拨")
                reqs = [
                    r for r in requirements
                    if self._as_int(r.get("场次ID")) == slot_id
                    and r.get("status") == "已确认"
                ]
                if not reqs:
                    raise ValueError(f"场次 {slot_id} 没有已确认的器材清单，无法调拨")

                item_lines: list[dict[str, Any]] = []
                for req in reqs:
                    name = (req.get("器材名称") or "").strip()
                    model = (req.get("器材型号") or "").strip()
                    required = self._as_int(req.get("需求数量")) or 0
                    candidates = self._candidate_items(name, model, held)
                    chosen = candidates[:required]
                    chosen_serials = [
                        (c.get("器材编号") or "").strip() for c in chosen
                    ]
                    # 立即占用，保证同组后续场次不会拿到同一编号
                    held.update(chosen_serials)
                    allocated = len(chosen_serials)
                    total_requested += required
                    total_allocated += allocated
                    item_lines.append({
                        "器材名称": name,
                        "器材型号": model,
                        "需求数量": required,
                        "实际调拨数量": allocated,
                        "缺件数量": required - allocated,
                        "器材编号": chosen_serials,
                    })

                lines.append({
                    "场次ID": slot_id,
                    "场地名称": slot.get("场地名称", ""),
                    "比赛时间": slot.get("比赛时间", ""),
                    "器材明细": item_lines,
                })

            shortage_total = total_requested - total_allocated
            transfer_status = self.COMPLETE if shortage_total == 0 else self.PARTIAL
            order = {
                "id": max((int(o.get("id", 0)) for o in orders), default=0) + 1,
                "status": "已确认" if shortage_total == 0 else "待确认",
                "pending": shortage_total > 0,
                "abnormal": shortage_total > 0,
                "调拨单号": transfer_no,
                "调拨人": operator,
                "场次IDs": normalized_ids,
                "申请总数": total_requested,
                "实际调拨总数": total_allocated,
                "缺件总数": shortage_total,
                "调拨状态": transfer_status,
                "缺件处理": shortage_policy if shortage_total else "",
                "调拨明细": lines,
                "释放编号": [],
                "登记编号": f"EQTR-{max((int(o.get('id', 0)) for o in orders), default=0) + 1:04d}",
                "负责人": operator,
                "生效版本": "v1.0",
                "备注说明": remark or "按场次器材清单批量调拨",
            }
            orders.append(order)
            return order

    # --------------------------------------------------------------- 释放调拨
    def release_transfer(self, transfer_no: str, reason: str = "等待补货") -> dict[str, Any]:
        transfer_no = (transfer_no or "").strip()
        if reason not in self.POLICIES:
            raise ValueError(f"缺件处理方式只能是：{'、'.join(self.POLICIES)}")
        with store.edit(self.MODULE):
            order = self.get_order(transfer_no)
            if order is None:
                raise KeyError(transfer_no)
            if order.get("调拨状态") == self.PUBLISHED:
                raise ValueError("调拨单已随赛程发布占用，不能释放")
            if order.get("调拨状态") in self.RELEASED_STATUSES:
                return order  # 幂等：重复释放返回原单

            released = [
                serial
                for line in order.get("调拨明细", [])
                for item in line.get("器材明细", [])
                for serial in item.get("器材编号", [])
            ]
            target = self.WAITING if reason == "等待补货" else self.REAPPLY
            order["调拨状态"] = target
            order["缺件处理"] = reason
            order["释放编号"] = released
            order["status"] = "待确认" if reason == "等待补货" else "已撤回"
            order["pending"] = reason == "等待补货"
            order["abnormal"] = reason == "重新申请"
            return order

    # ----------------------------------------------------- 保留/释放器材查询
    def holding_detail(self, transfer_no: str) -> dict[str, Any]:
        """按原调拨单号查看本次入库保留与已释放的器材，以及当前可再申请的库存。"""
        order = self.get_order(transfer_no)
        if order is None:
            raise KeyError(transfer_no)

        all_serials = [
            serial
            for line in order.get("调拨明细", [])
            for item in line.get("器材明细", [])
            for serial in item.get("器材编号", [])
        ]
        is_released = order.get("调拨状态") in self.RELEASED_STATUSES
        held_by_others = self._held_serials()

        available: list[dict[str, Any]] = []
        for item in store.cross_read("equipment_item"):
            serial = (item.get("器材编号") or "").strip()
            if (item.get("来源") == "仓库"
                    and item.get("核验状态") == "已核验"
                    and item.get("status") == "已确认"
                    and serial not in held_by_others):
                available.append({
                    "器材编号": serial,
                    "器材名称": item.get("器材名称", ""),
                    "器材型号": item.get("器材型号", ""),
                })

        return {
            "调拨单号": order.get("调拨单号"),
            "调拨状态": order.get("调拨状态"),
            "缺件处理": order.get("缺件处理", ""),
            "保留器材编号": [] if is_released else all_serials,
            "已释放器材编号": all_serials if is_released else [],
            "当前仓库可用库存": available,
        }

    # ----------------------------------------------------------- 场次齐套查验
    def match_equipment_status(self, slot_id: int) -> dict[str, Any]:
        """供场次发布接口调用：返回该场次器材是否齐套、缺件应等待还是重新申请。"""
        slot_id = self._as_int(slot_id)
        reqs = [
            r for r in store.cross_read("equipment_requirement")
            if self._as_int(r.get("场次ID")) == slot_id
            and r.get("status") == "已确认"
        ]
        if not reqs:
            return {
                "场次ID": slot_id,
                "有器材清单": False,
                "可发布": True,
                "提示": "本场次无器材清单要求",
                "清单明细": [],
            }

        covering_orders = [
            o for o in store.rows(self.MODULE)
            if slot_id in (o.get("场次IDs") or [])
        ]
        # 优先采信仍占用库存的有效调拨单；全部释放后才回落到最近一张释放单
        covering = next(
            (o for o in covering_orders
             if o.get("调拨状态") not in self.RELEASED_STATUSES),
            covering_orders[-1] if covering_orders else None,
        )
        lines_by_slot: dict[int, list[dict[str, Any]]] = {}
        if covering is not None:
            for line in covering.get("调拨明细", []):
                lines_by_slot[line.get("场次ID")] = line.get("器材明细", [])

        details: list[dict[str, Any]] = []
        all_complete = covering is not None and covering.get("调拨状态") in self.HOLDING_STATUSES
        for req in reqs:
            name = (req.get("器材名称") or "").strip()
            model = (req.get("器材型号") or "").strip()
            required = self._as_int(req.get("需求数量")) or 0
            item_line = next(
                (it for it in lines_by_slot.get(slot_id, [])
                 if it.get("器材名称") == name and it.get("器材型号") == model),
                None,
            )
            allocated = item_line.get("实际调拨数量", 0) if item_line else 0
            shortage = max(required - allocated, 0)
            if shortage:
                all_complete = False
            details.append({
                "器材名称": name,
                "器材型号": model,
                "需求数量": required,
                "实际调拨数量": allocated,
                "缺件数量": shortage,
                "器材编号": item_line.get("器材编号", []) if item_line else [],
            })

        if covering is None:
            hint = "尚未办理器材调拨单，不能发布赛程"
        elif covering.get("调拨状态") in self.RELEASED_STATUSES:
            policy = covering.get("缺件处理", "等待补货")
            hint = (
                "调拨单已释放，应等待备件入库后重新申请"
                if policy == "等待补货"
                else "调拨单已释放，应重新提交器材调拨申请"
            )
        elif all_complete:
            hint = "器材已齐套，可发布赛程"
        else:
            policy = covering.get("缺件处理", "等待补货")
            hint = (
                f"器材缺件 {sum(d['缺件数量'] for d in details)} 台，"
                + ("应等待备件入库补齐" if policy == "等待补货"
                   else "应释放后重新申请调拨")
            )

        return {
            "场次ID": slot_id,
            "有器材清单": True,
            "调拨单号": covering.get("调拨单号") if covering else None,
            "调拨状态": covering.get("调拨状态") if covering else None,
            "缺件处理": covering.get("缺件处理", "") if covering else "",
            "可发布": bool(all_complete),
            "提示": hint,
            "清单明细": details,
        }

    def mark_published_for_match(self, slot_id: int) -> list[dict[str, Any]]:
        """赛程发布成功后，把覆盖该场次的有效调拨单置为已占用，保留实际调拨数量。"""
        slot_id = self._as_int(slot_id)
        published: list[dict[str, Any]] = []
        with store.edit(self.MODULE):
            for order in store.rows(self.MODULE):
                if (slot_id in (order.get("场次IDs") or [])
                        and order.get("调拨状态") in (self.PARTIAL, self.COMPLETE)):
                    order["调拨状态"] = self.PUBLISHED
                    order["status"] = "已确认"
                    order["pending"] = False
                    published.append(order)
        return published


transfer_service = EquipmentTransferService()
