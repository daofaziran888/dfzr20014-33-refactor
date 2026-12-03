"""结算出账专用接口：凭原受理号受理/重投、状态核对、原单复查与来源审计。

通用资源路由 ``/api/{module}`` 仍负责结算单的登记、查询和动作；本路由提供
「合同计价依据 → 出账」的交接流程，且在路由汇总中先于通用动态路由注册。
部分路径提供同义别名，便于会计/采购脚本按不同习惯调用同一能力。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.services import service_for

router = APIRouter(prefix="/api/settlement", tags=["结算出账"])


class AcceptPayload(BaseModel):
    """会计月结申请：以原受理号作为幂等键，金额由合同计价依据计算。"""

    model_config = ConfigDict(str_strip_whitespace=True)

    受理编号: str = Field(min_length=1, max_length=100, pattern=r"\S")
    承运商: str = Field(min_length=1, max_length=100, pattern=r"\S")
    结算周期: str = Field(min_length=1, max_length=40, pattern=r"\S")
    备注说明: str | None = Field(default=None, max_length=500)


class AcceptResult(BaseModel):
    ok: bool
    state: str
    message: str
    replayed: bool = False
    acceptance_no: str | None = None
    entry: dict[str, Any] | None = None
    basis: dict[str, Any] | None = None


def _settlement_service():
    service = service_for("settlement")
    if service is None:  # pragma: no cover - 注册表始终包含 settlement
        raise HTTPException(status_code=404, detail="未知业务模块：settlement")
    return service


@router.post("/accept", response_model=AcceptResult, summary="凭原受理号提交/重投结算申请并出账")
@router.post("/bill", response_model=AcceptResult, include_in_schema=False)
@router.post("/apply", response_model=AcceptResult, include_in_schema=False)
def accept_settlement(payload: AcceptPayload) -> AcceptResult:
    service = _settlement_service()
    result = service.accept_settlement(
        payload.受理编号, payload.承运商, payload.结算周期, payload.备注说明
    )
    if result.get("conflict"):
        raise HTTPException(status_code=409, detail=result["message"])
    return AcceptResult(
        ok=bool(result.get("ok")),
        state=str(result.get("state", "")),
        message=str(result.get("message", "")),
        replayed=bool(result.get("replayed", False)),
        acceptance_no=result.get("acceptance_no"),
        entry=result.get("entry"),
        basis=result.get("basis"),
    )


@router.get("/accept/{acceptance_no}", summary="核对原受理已经出账还是仍需计费")
@router.get("/acceptances/{acceptance_no}", include_in_schema=False)
def acceptance_status(acceptance_no: str) -> dict[str, Any]:
    return _settlement_service().acceptance_status(acceptance_no)


@router.get("/preview", summary="按当前合同计价依据试算（不写账单）")
@router.get("/preview-billing", include_in_schema=False)
def preview_billing(request: Request) -> dict[str, Any]:
    # 同时接受中文领域参数与英文别名，方便采购/会计脚本调用。
    params = request.query_params
    carrier = (params.get("承运商") or params.get("carrier") or "").strip()
    period = (params.get("结算周期") or params.get("period") or "").strip()
    if not carrier:
        raise HTTPException(status_code=422, detail="缺少查询参数：承运商")
    return _settlement_service().preview_billing(carrier, period)


@router.get("/bills/{number}", summary="按账单原号（登记编号/受理号）复查原单及合同来源")
@router.get("/by-number/{number}", include_in_schema=False)
def get_bill_by_number(number: str) -> dict[str, Any]:
    service = _settlement_service()
    bill = service.find_bill_by_number(number)
    if bill is None:
        raise HTTPException(status_code=404, detail=f"结算单 {number} 不存在或已归档")
    return {"bill": bill, "verification": service.verify_settlement_row(bill)}


@router.get("/recompute/{entry_id}", summary="按原签约资料复算指定结算单并核对来源")
def recompute_entry(entry_id: int) -> dict[str, Any]:
    report = _settlement_service().recompute_entry(entry_id)
    if report is None:
        raise HTTPException(status_code=404, detail=f"结算单 {entry_id} 不存在或已归档")
    return report


@router.get("/audit", summary="逐份核对生效金额的合同来源与待人工补核明细")
@router.get("/provenance", include_in_schema=False)
def audit_provenance() -> dict[str, Any]:
    return _settlement_service().audit_provenance()
