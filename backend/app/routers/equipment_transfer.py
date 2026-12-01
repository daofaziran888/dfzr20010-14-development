"""器材调拨接口：整组提交调拨单、释放、保留/释放查询、场次齐套查验。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.schemas import ActionResult
from app.services.equipment_transfer import transfer_service

router = APIRouter(prefix="/api/equipment-transfers", tags=["器材调拨"])


class TransferInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    transfer_no: str = Field(min_length=1, max_length=100, alias="调拨单号")
    operator: str = Field(min_length=1, max_length=100, alias="调拨人")
    slot_ids: list[int] = Field(min_length=1, alias="场次IDs")
    shortage_policy: str = Field(default="等待补货", alias="缺件处理")
    remark: str | None = Field(default=None, alias="备注说明")


class ReleaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reason: str = Field(default="等待补货", alias="处理方式")


def _do_release(transfer_no: str, reason: str) -> ActionResult:
    try:
        order = transfer_service.release_transfer(transfer_no, reason)
    except KeyError:
        raise HTTPException(
            status_code=404, detail=f"调拨单「{transfer_no}」不存在"
        ) from None
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ActionResult(
        ok=True,
        message=f"调拨单「{transfer_no}」已释放（{order['调拨状态']}），库存已退回仓库",
        entry=order,
    )


@router.post("/{transfer_no}/release", response_model=ActionResult)
def release_transfer_default(transfer_no: str) -> ActionResult:
    """释放调拨单，缺件默认按「等待补货」处理，库存退回仓库。"""
    return _do_release(transfer_no, "等待补货")


@router.post("/{transfer_no}/release/policy", response_model=ActionResult)
def release_transfer(transfer_no: str, payload: ReleaseInput) -> ActionResult:
    """释放调拨单并显式指定处理方式（等待补货/重新申请）。"""
    return _do_release(transfer_no, payload.reason)


@router.post("", response_model=ActionResult, status_code=201)
def submit_transfer(payload: TransferInput) -> ActionResult:
    """按场次器材清单批量办理调拨；相同调拨单号重投返回原单（幂等）。"""
    try:
        order = transfer_service.submit_transfer(
            transfer_no=payload.transfer_no,
            operator=payload.operator,
            slot_ids=payload.slot_ids,
            shortage_policy=payload.shortage_policy,
            remark=payload.remark or "",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    shortage = order.get("缺件总数", 0)
    if shortage:
        message = (
            f"调拨单「{order['调拨单号']}」已提交：实际调拨 "
            f"{order['实际调拨总数']}/{order['申请总数']}，缺件 {shortage}，"
            f"处理方式：{order['缺件处理']}"
        )
    else:
        message = f"调拨单「{order['调拨单号']}」已提交，器材齐套"
    return ActionResult(ok=True, message=message, entry=order)


@router.get("")
def list_transfers() -> list[dict]:
    return transfer_service.list_orders()


@router.get("/{transfer_no}")
def get_transfer(transfer_no: str) -> dict:
    order = transfer_service.get_order(transfer_no)
    if order is None:
        raise HTTPException(status_code=404, detail=f"调拨单「{transfer_no}」不存在")
    return order


@router.get("/{transfer_no}/holdings")
def transfer_holdings(transfer_no: str) -> dict:
    """失败后凭原调拨号查询本次入库保留与已释放的器材编号。"""
    try:
        return transfer_service.holding_detail(transfer_no)
    except KeyError:
        raise HTTPException(
            status_code=404, detail=f"调拨单「{transfer_no}」不存在"
        ) from None


@router.get("/matches/{slot_id}/readiness")
def match_equipment_readiness(slot_id: int) -> dict:
    """赛程发布前的器材查验：齐套才可发布，缺件时提示等待补货或重新申请。"""
    status = transfer_service.match_equipment_status(slot_id)
    if status.get("有器材清单") and not status.get("可发布"):
        # 保留 200 并以可发布字段表达，发布接口本身会再做一次硬校验
        status["ok"] = False
    else:
        status["ok"] = True
    return status
