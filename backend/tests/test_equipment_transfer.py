"""器材批量调拨业务测试：库存占用、幂等重投、缺件释放、场次发布查验。

场景：清单 A（场次 5）需三台且库存可满足；清单 B（场次 6）同样需三台，
但仓库只有五台已核验计时器，另有两台备件待核验、一台场地自带计时器。
调拨人一次提交整组调拨单，覆盖库存上限、编号去重、型号与来源校验等规则。
"""
from __future__ import annotations

import importlib
import os
import sys
from unittest.mock import patch

import pytest


@pytest.fixture
def fresh_store(tmp_path):
    db_path = str(tmp_path / "test.sqlite3")

    for key in list(sys.modules):
        if key.startswith("app.") or key == "app":
            del sys.modules[key]

    with patch.dict(os.environ, {"WORKBENCH_DB": db_path}):
        import app.store as mod_store
        mod_store.store = mod_store.Store()

        import app.services.base
        import app.services

        names = [
            "athlete", "award", "certificate", "contingency", "equipment",
            "equipment_item", "equipment_requirement", "equipment_transfer",
            "legacy", "match_slot", "media_broadcast", "protest", "ranking",
            "referee", "score_entry", "sport_event", "summary", "team_roster",
            "timeline", "venue_plan", "volunteer",
        ]
        for n in names:
            importlib.reload(importlib.import_module(f"app.services.{n}"))
        importlib.reload(importlib.import_module("app.services"))

        yield mod_store.store


def _verified_serials(store):
    return sorted(
        item["器材编号"] for item in store.cross_read("equipment_item")
        if item.get("来源") == "仓库" and item.get("核验状态") == "已核验"
    )


class TestEquipmentTransferBatch:

    def test_01_seed_inventory_excludes_venue_owned(self, fresh_store):
        """仓库已核验库存只有五台；场地自带与待核验备件都不计入。"""
        from app.store import store
        assert _verified_serials(store) == [
            "TIMER-001", "TIMER-002", "TIMER-003", "TIMER-004", "TIMER-005"
        ]
        venue_owned = next(
            i for i in store.cross_read("equipment_item")
            if i["器材编号"] == "TIMER-S1"
        )
        assert venue_owned["来源"] == "场地自带"

    def test_02_submit_two_batches_together_allocates_five_and_short_one(self, fresh_store):
        """调拨人一次提交 A、B 两场：A 齐套三台，B 只拿到两台、缺一台。"""
        from app.services.equipment_transfer import transfer_service

        order = transfer_service.submit_transfer(
            transfer_no="TRF-2026-001",
            operator="刘调拨",
            slot_ids=[5, 6],
            shortage_policy="等待补货",
        )
        assert order["申请总数"] == 6
        assert order["实际调拨总数"] == 5
        assert order["缺件总数"] == 1
        assert order["调拨状态"] == transfer_service.PARTIAL

        lines = {line["场次ID"]: line for line in order["调拨明细"]}
        a_serials = [s for it in lines[5]["器材明细"] for s in it["器材编号"]]
        b_line = lines[6]["器材明细"][0]
        b_serials = b_line["器材编号"]
        assert len(a_serials) == 3
        assert b_line["实际调拨数量"] == 2
        assert b_line["缺件数量"] == 1
        # 同一编号不能分到两个场地
        assert set(a_serials).isdisjoint(b_serials)
        # 场地自带器材不能被占用
        assert "TIMER-S1" not in a_serials + b_serials
        # 五台已核验库存全部被保留
        assert sorted(a_serials + b_serials) == [
            "TIMER-001", "TIMER-002", "TIMER-003", "TIMER-004", "TIMER-005"
        ]

    def test_03_transfer_cannot_exceed_verified_stock(self, fresh_store):
        """需求 6 台但仓库只有 5 台已核验库存：最多调拨 5 台，缺 1 台。"""
        from app.services.equipment_transfer import transfer_service
        from app.store import store

        slots = store.cross_read("match_slot")
        new_slot_id = max(s["id"] for s in slots) + 1
        slots.append({
            "id": new_slot_id, "status": "草稿", "pending": True, "abnormal": False,
            "所属赛项": "男子100米", "比赛时间": "2026-09-04 10:00",
            "对阵双方": "超量申请组", "裁判安排": "", "场地名称": "主体育场",
            "登记编号": f"MATC-{new_slot_id:04d}", "负责人": "测试",
            "生效版本": "v1.0", "备注说明": "需求超过已核验库存",
        })
        store.write_to_module("match_slot", slots)

        reqs = store.cross_read("equipment_requirement")
        reqs.append({
            "id": max(r["id"] for r in reqs) + 1,
            "status": "已确认", "pending": False, "abnormal": False,
            "场次ID": new_slot_id, "器材名称": "电子计时器", "器材型号": "TM-X100",
            "需求数量": 6, "登记编号": "EQRQ-OVER", "负责人": "测试",
            "生效版本": "v1.0", "备注说明": "库存仅 5 台",
        })
        store.write_to_module("equipment_requirement", reqs)

        order = transfer_service.submit_transfer(
            transfer_no="TRF-OVER", operator="刘调拨", slot_ids=[new_slot_id],
        )
        line = order["调拨明细"][0]["器材明细"][0]
        assert line["需求数量"] == 6
        assert line["实际调拨数量"] == 5
        assert line["缺件数量"] == 1
        assert len(line["器材编号"]) == 5
        assert "TIMER-S1" not in line["器材编号"]

    def test_04_idempotent_resubmit_returns_original_order(self, fresh_store):
        """失败后用原调拨号重投，返回原单且不重复占用库存。"""
        from app.services.equipment_transfer import transfer_service

        first = transfer_service.submit_transfer(
            transfer_no="TRF-2026-001", operator="刘调拨", slot_ids=[5, 6],
        )
        again = transfer_service.submit_transfer(
            transfer_no="TRF-2026-001", operator="刘调拨", slot_ids=[5, 6],
        )
        assert again["id"] == first["id"]
        assert again["实际调拨总数"] == first["实际调拨总数"] == 5
        assert len(transfer_service.list_orders()) == 1

    def test_05_holdings_show_retained_serials_while_holding(self, fresh_store):
        """未释放时凭原单号可查保留的器材编号与空的可用库存。"""
        from app.services.equipment_transfer import transfer_service

        transfer_service.submit_transfer(
            transfer_no="TRF-2026-001", operator="刘调拨", slot_ids=[5, 6],
        )
        detail = transfer_service.holding_detail("TRF-2026-001")
        assert len(detail["保留器材编号"]) == 5
        assert detail["已释放器材编号"] == []
        assert detail["当前仓库可用库存"] == []

    def test_06_publish_a_schedule_from_combined_order(self, fresh_store):
        """同批提交 A、B 后，A 齐套三台可先发布赛程，B 仍缺一台被拦截。"""
        from app.services.equipment_transfer import transfer_service
        from app.services.match_slot import MatchSlotService

        order = transfer_service.submit_transfer(
            transfer_no="TRF-2026-001", operator="刘调拨", slot_ids=[5, 6],
        )
        lines = {line["场次ID"]: line for line in order["调拨明细"]}
        assert lines[5]["器材明细"][0]["实际调拨数量"] == 3
        assert lines[6]["器材明细"][0]["实际调拨数量"] == 2

        assert transfer_service.match_equipment_status(5)["可发布"] is True
        assert transfer_service.match_equipment_status(6)["可发布"] is False

        svc = MatchSlotService()
        result_a, msg_a = svc.run_action(5, "发布赛程")
        assert result_a is not None, msg_a
        assert result_a["status"] == "已确认"

        # 整组单据随 A 的发布转为已占用，实际调拨数量保留
        published = transfer_service.get_order("TRF-2026-001")
        assert published["调拨状态"] == transfer_service.PUBLISHED
        assert published["实际调拨总数"] == 5

        # B 缺件，发布被拦截
        result_b, msg_b = svc.run_action(6, "发布赛程")
        assert result_b is None
        assert "器材调拨未齐套" in msg_b

        # 已发布占用的调拨单不能释放
        with pytest.raises(ValueError, match="已随赛程发布"):
            transfer_service.release_transfer("TRF-2026-001")

    def test_07_reapply_path_after_release(self, fresh_store):
        """B 单独申请缺件被拦后，按重新申请释放，可查释放编号并另立单号。"""
        from app.services.equipment_transfer import transfer_service
        from app.services.match_slot import MatchSlotService

        # A 先单独齐套占用三台
        transfer_service.submit_transfer(
            transfer_no="TRF-A", operator="刘调拨", slot_ids=[5],
        )
        MatchSlotService().run_action(5, "发布赛程")

        # B 此时只能拿到两台，缺一台
        order_b = transfer_service.submit_transfer(
            transfer_no="TRF-B", operator="刘调拨", slot_ids=[6],
        )
        assert order_b["缺件总数"] == 1
        blocked = transfer_service.match_equipment_status(6)
        assert blocked["可发布"] is False
        assert "等待备件入库" in blocked["提示"]

        result, msg = MatchSlotService().run_action(6, "发布赛程")
        assert result is None
        assert "器材调拨未齐套" in msg

        released = transfer_service.release_transfer("TRF-B", "重新申请")
        assert released["调拨状态"] == transfer_service.REAPPLY
        assert len(released["释放编号"]) == 2

        detail = transfer_service.holding_detail("TRF-B")
        assert detail["保留器材编号"] == []
        assert len(detail["已释放器材编号"]) == 2
        available_serials = {x["器材编号"] for x in detail["当前仓库可用库存"]}
        assert available_serials == {"TIMER-004", "TIMER-005"}
        assert "TIMER-S1" not in available_serials

        # 释放后重新申请同一场次允许另立单号，仍只能拿到两台
        retry = transfer_service.submit_transfer(
            transfer_no="TRF-B-RETRY", operator="刘调拨", slot_ids=[6],
        )
        assert retry["实际调拨总数"] == 2
        assert retry["缺件总数"] == 1
        assert transfer_service.match_equipment_status(6)["调拨单号"] == "TRF-B-RETRY"

    def test_08_waiting_policy_unblocks_after_restock_verified(self, fresh_store):
        """等待补货策略：备件核验入库后重新申请即可齐套并发布。"""
        from app.services.equipment_transfer import transfer_service
        from app.services.match_slot import MatchSlotService
        from app.store import store

        transfer_service.submit_transfer(
            transfer_no="TRF-A", operator="刘调拨", slot_ids=[5],
        )
        MatchSlotService().run_action(5, "发布赛程")
        transfer_service.submit_transfer(
            transfer_no="TRF-B", operator="刘调拨", slot_ids=[6],
            shortage_policy="等待补货",
        )
        transfer_service.release_transfer("TRF-B", "等待补货")
        waiting = transfer_service.match_equipment_status(6)
        assert waiting["可发布"] is False
        assert "等待备件入库" in waiting["提示"]

        # 备件 TIMER-006 核验入库：仓库可用库存恢复
        with store.edit("equipment_item"):
            item = next(
                i for i in store.rows("equipment_item")
                if i["器材编号"] == "TIMER-006"
            )
            item["核验状态"] = "已核验"
            item["status"] = "已确认"
            item["pending"] = False
            item["abnormal"] = False

        retry = transfer_service.submit_transfer(
            transfer_no="TRF-B-RESTOCK", operator="刘调拨", slot_ids=[6],
        )
        assert retry["实际调拨总数"] == 3
        assert retry["缺件总数"] == 0
        assert retry["调拨状态"] == transfer_service.COMPLETE

        result, msg = MatchSlotService().run_action(6, "发布赛程")
        assert result is not None, msg
        assert result["status"] == "已确认"
        assert transfer_service.get_order("TRF-B-RESTOCK")["调拨状态"] == \
            transfer_service.PUBLISHED

    def test_09_duplicate_serial_cannot_serve_two_venues(self, fresh_store):
        """两场同时间申请同一批计时器：编号集合互不重叠。"""
        from app.services.equipment_transfer import transfer_service

        order = transfer_service.submit_transfer(
            transfer_no="TRF-DUP", operator="刘调拨", slot_ids=[5, 6],
        )
        used: dict[str, int] = {}
        for line in order["调拨明细"]:
            for item in line["器材明细"]:
                for serial in item["器材编号"]:
                    assert serial not in used, f"{serial} 被重复分配"
                    used[serial] = line["场次ID"]
        assert len(used) == 5

    def test_10_model_mismatch_and_venue_owned_not_counted(self, fresh_store):
        """型号不符的单件不能替代清单要求；场地自带器材永远不进候选库存。"""
        from app.services.equipment_transfer import transfer_service
        from app.store import store

        # 新建一个只要求 TM-PRO 型号的场次与清单，仓库没有该型号库存
        slots = store.cross_read("match_slot")
        new_slot_id = max(s["id"] for s in slots) + 1
        slots.append({
            "id": new_slot_id, "status": "草稿", "pending": True, "abnormal": False,
            "所属赛项": "男子100米", "比赛时间": "2026-09-04 09:00",
            "对阵双方": "型号测试组", "裁判安排": "", "场地名称": "主体育场",
            "登记编号": f"MATC-{new_slot_id:04d}", "负责人": "测试",
            "生效版本": "v1.0", "备注说明": "型号不匹配测试",
        })
        store.write_to_module("match_slot", slots)

        reqs = store.cross_read("equipment_requirement")
        reqs.append({
            "id": max(r["id"] for r in reqs) + 1,
            "status": "已确认", "pending": False, "abnormal": False,
            "场次ID": new_slot_id, "器材名称": "电子计时器", "器材型号": "TM-PRO",
            "需求数量": 1, "登记编号": "EQRQ-NEW", "负责人": "测试",
            "生效版本": "v1.0", "备注说明": "仓库无此型号",
        })
        store.write_to_module("equipment_requirement", reqs)

        order = transfer_service.submit_transfer(
            transfer_no="TRF-MODEL", operator="刘调拨", slot_ids=[new_slot_id],
        )
        line = order["调拨明细"][0]["器材明细"][0]
        assert line["器材型号"] == "TM-PRO"
        assert line["实际调拨数量"] == 0
        assert line["缺件数量"] == 1
        assert line["器材编号"] == []
        # 五台 TM-X100（含场地自带 TIMER-S1）都未被占用
        detail = transfer_service.holding_detail("TRF-MODEL")
        assert detail["保留器材编号"] == []
        available = {x["器材编号"] for x in detail["当前仓库可用库存"]}
        assert available == {
            "TIMER-001", "TIMER-002", "TIMER-003", "TIMER-004", "TIMER-005"
        }
        assert "TIMER-S1" not in available

    def test_11_missing_requirement_rejects_transfer(self, fresh_store):
        """没有器材清单的场次不能办理调拨。"""
        from app.services.equipment_transfer import transfer_service

        with pytest.raises(ValueError, match="没有已确认的器材清单"):
            transfer_service.submit_transfer(
                transfer_no="TRF-EMPTY", operator="刘调拨", slot_ids=[1],
            )

    def test_12_release_is_idempotent_and_unknown_number_404(self, fresh_store):
        """重复释放幂等；未知调拨号按不存在处理。"""
        from app.services.equipment_transfer import transfer_service

        transfer_service.submit_transfer(
            transfer_no="TRF-B", operator="刘调拨", slot_ids=[6],
        )
        first = transfer_service.release_transfer("TRF-B")
        second = transfer_service.release_transfer("TRF-B")
        assert first["id"] == second["id"]
        assert second["调拨状态"] == transfer_service.WAITING

        with pytest.raises(KeyError):
            transfer_service.holding_detail("NOT-EXIST")
