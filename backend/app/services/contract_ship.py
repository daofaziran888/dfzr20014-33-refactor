"""承运合同领域服务：货主与承运商签订框架合同，合同单价作为结算依据。

单价文本解释与合同计价依据解析统一收拢到 :mod:`app.services.pricing`，
签约登记、合同查询与运费结算共用同一套金额口径，避免三处解析漂移。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.pricing import (
    ContractBasis,
    explain_basis_status,
    parse_amount,
    parse_unit_price,
    price_value,
    resolve_contract_basis,
)
from app.store import store

# 共享金额解释的再导出：调用方仍可从本模块直接引用共用解析函数。
parse_freight_price = parse_unit_price
interpret_price = parse_unit_price


class ContractShipService(BaseModuleService):
    MODULE = "contract_ship"
    ENTITY = "框架合同"
    OPERATION_TERM = "签订合同"
    ACTION_HOLD = None
    LIST_FIELDS = ["承运商", "合同期限", "运费单价", "结算方式", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["承运商", "合同期限", "运费单价"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"签订合同": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    SETTLEMENT_MODES = {"月结", "季结", "次结", "预付"}

    def _on_created(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        # 未显式给登记编号时按种子约定补 CONT-xxxx，作为结算依据核对的原号；
        # 调用方已保存的编号（含更正合同自带编号）原样保留。
        if not str(entry.get("登记编号") or "").strip():
            entry["登记编号"] = f"CONT-{int(entry['id']):04d}"

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        mode = str(values.get("结算方式", "")).strip()
        if mode and mode not in self.SETTLEMENT_MODES:
            return f"结算方式必须为{'、'.join(sorted(self.SETTLEMENT_MODES))}之一"
        # 与历史相同的两条报错，解析口径改为共享金额解释。
        reading = parse_amount(values.get("运费单价", "0"))
        if not reading.valid:
            return "运费单价必须为有效数字"
        if reading.amount <= 0:
            return "运费单价必须大于0"
        return None

    def get_unit_price(self, carrier_name: str) -> float:
        """返回指定承运商第一份已确认合同的运费单价（数值口径不变）。

        历史行为：按档案顺序取第一份 ``status == 已确认`` 的合同，解析失败
        返回 0.0；解析本身已改用共享金额解释（``元`` / ``元/吨`` 等写法一致）。
        """
        rows = store.rows(self.MODULE)
        for row in rows:
            if row.get("承运商") == carrier_name and row.get("status") == "已确认":
                return price_value(row.get("运费单价", "0"), 0.0)
        return 0.0

    def get_contract_basis(
        self, carrier_name: str, *, preference: str = "latest"
    ) -> ContractBasis | None:
        """返回承运商当前生效的合同计价依据（含合同身份与原文单位写法）。"""
        return resolve_contract_basis(store.rows(self.MODULE), carrier_name, preference=preference)

    def basis_report(self, carrier_name: str) -> dict[str, Any]:
        """采购查询用：从原合同校对金额和单位，同时说明依据是否就绪。"""
        report = explain_basis_status(store.rows(self.MODULE), carrier_name)
        basis = report.pop("basis", None)
        return {
            "承运商": carrier_name,
            "依据就绪": report["ready"],
            "说明": report["reason"],
            "合同计价依据": basis.to_snapshot() if isinstance(basis, ContractBasis) else None,
        }

    def find_by_number(self, contract_no: str) -> dict[str, Any] | None:
        """按合同登记编号（原号）精确查找合同档案。"""
        number = str(contract_no or "").strip()
        return next(
            (row for row in store.rows(self.MODULE) if str(row.get("登记编号", "") or "") == number),
            None,
        )

    def submit_correction(
        self,
        carrier_name: str,
        new_price: Any,
        *,
        contract_term: str | None = None,
        settlement_mode: str | None = None,
        owner: str | None = None,
        version: str | None = None,
        remark: str | None = None,
    ) -> tuple[dict[str, Any] | None, list[str]]:
        """登记一份「单价更正」合同并直接签订确认。

        更正以新的合同档案行（新登记编号、递增生效版本）落库，原签约资料
        原样保留，因此历史账单仍可凭原合同复算；新结算重投时按最新已确认
        更正合同取值。``new_price`` 的单位写法（如 ``100元`` / ``100元/吨``）
        原样保存，解析交给共享金额解释。
        """
        rows = store.rows(self.MODULE)
        carrier_name = str(carrier_name).strip()
        prior = [row for row in rows if row.get("承运商") == carrier_name]
        latest = prior[-1] if prior else None
        old_raw = latest.get("运费单价") if latest else None

        # 继承原合同的期限/结算方式；原档案缺失或写法无效时回退到安全默认，
        # 避免把 None 转成字符串 "None" 触发校验（缺失值按现有口径不阻断登记）。
        inherited_term = str((latest or {}).get("合同期限") or "").strip()
        term = contract_term or (inherited_term if inherited_term else "合同单价更正")
        inherited_mode = str((latest or {}).get("结算方式") or "").strip()
        mode = settlement_mode or (
            inherited_mode if inherited_mode in self.SETTLEMENT_MODES else "月结"
        )
        person = owner or (latest.get("负责人") if latest else None)

        if version is None:
            next_version = 1
            for row in prior:
                token = str(row.get("生效版本", "v1") or "v1").lstrip("vV")
                try:
                    next_version = max(next_version, int(token) + 1)
                except ValueError:
                    continue
            version = f"v{next_version}"

        note = f"合同单价更正：{old_raw if old_raw not in (None, '') else '缺失'} → {new_price}"
        if remark:
            note = f"{note}；{remark}"

        entry, missing = self.create_entry(
            {
                "承运商": carrier_name,
                "合同期限": term,
                "运费单价": new_price,
                "结算方式": mode,
                "负责人": person,
                "生效版本": version,
                "备注说明": note,
            }
        )
        if missing or entry is None:
            return entry, missing
        confirmed, _message = self.run_action(entry["id"], "签订合同")
        return (confirmed or entry), []

    # ── 接口别名：采购查询与更正职责的不同命名 ──
    query_basis = basis_report
    get_basis_report = basis_report
    resolve_basis = get_contract_basis
    correct_price = submit_correction
    submit_price_correction = submit_correction
    get_contract_by_number = find_by_number
