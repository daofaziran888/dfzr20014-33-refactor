"""框架合同计价依据查询与单价更正接口。

采购用本路由返回的「合同计价依据」从原合同校对金额和单位；合同档案提交
100 元更正时通过 ``/corrections`` 登记一份新的已确认更正合同，原签约资料
保留，结算重投即按最新依据出账。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.schemas import ActionResult
from app.services import service_for

router = APIRouter(prefix="/api/contract_ship", tags=["合同计价依据"])


class CorrectionPayload(BaseModel):
    """合同单价更正：以新合同档案行落库并签订确认，单位写法原样保存。"""

    model_config = ConfigDict(str_strip_whitespace=True)

    承运商: str = Field(min_length=1, max_length=100, pattern=r"\S")
    运费单价: str = Field(min_length=1, max_length=60, pattern=r"\S")
    合同期限: str | None = Field(default=None, max_length=120)
    结算方式: str | None = Field(default=None, max_length=20)
    负责人: str | None = Field(default=None, max_length=60)
    生效版本: str | None = Field(default=None, max_length=20)
    备注说明: str | None = Field(default=None, max_length=500)


def _contract_service():
    service = service_for("contract_ship")
    if service is None:  # pragma: no cover - 注册表始终包含 contract_ship
        raise HTTPException(status_code=404, detail="未知业务模块：contract_ship")
    return service


@router.get("/basis", summary="查询承运商当前合同计价依据（金额、单位、合同原号）")
@router.get("/price", include_in_schema=False)
def contract_basis(request: Request) -> dict[str, Any]:
    params = request.query_params
    carrier = (params.get("承运商") or params.get("carrier") or "").strip()
    preference = (params.get("preference") or "latest").strip()
    if not carrier:
        raise HTTPException(status_code=422, detail="缺少查询参数：承运商")
    service = _contract_service()
    if preference == "first":
        basis = service.get_contract_basis(carrier, preference="first")
        return {
            "承运商": carrier,
            "依据就绪": basis is not None and basis.valid,
            "合同计价依据": basis.to_snapshot() if basis is not None else None,
        }
    return service.basis_report(carrier)


@router.post("/corrections", response_model=ActionResult, summary="提交合同单价更正并确认")
def submit_correction(payload: CorrectionPayload) -> ActionResult:
    service = _contract_service()
    entry, missing = service.submit_correction(
        payload.承运商,
        payload.运费单价,
        contract_term=payload.合同期限,
        settlement_mode=payload.结算方式,
        owner=payload.负责人,
        version=payload.生效版本,
        remark=payload.备注说明,
    )
    if missing or entry is None:
        return ActionResult(ok=False, message=f"合同更正未受理：{'、'.join(missing or [])}")
    return ActionResult(
        ok=True,
        message=(
            f"合同单价更正已登记并签订：{entry.get('登记编号')} "
            f"运费单价「{entry.get('运费单价')}」（{entry.get('生效版本')}）"
        ),
        entry=entry,
    )


@router.get("/numbers/{contract_no}", summary="按合同登记编号查询原合同档案")
def get_contract_by_number(contract_no: str) -> dict[str, Any]:
    service = _contract_service()
    entry = service.find_by_number(contract_no)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"框架合同 {contract_no} 不存在或已归档")
    basis = service.get_contract_basis(str(entry.get("承运商", "")), preference="first")
    return {"contract": entry, "basis": basis.to_snapshot() if basis is not None else None}
