"""合同单价与运费结算共用的「金额解释」和「合同计价依据」。

历史上框架合同运费单价在三处各自解析，且口径略有分叉：

* 签约登记校验 ``ContractShipService._validate_business``；
* 合同查询 ``ContractShipService.get_unit_price``（只取第一份已确认合同）；
* 运费结算 ``SettlementService.compute_settlement``（取第一份同名承运商合同，
  不区分状态）。

本模块把两件事收拢到同一处：

1. ``parse_amount`` —— 金额/单价文本解释。原样保留已保存的单位写法
   （``6500元/吨``、``90元``、``100元每吨``、``6000`` 均可），数值口径与
   历史 ``replace("元/吨", "").replace("元", "").strip() + float`` 完全一致，
   解析失败时返回 ``valid=False`` 而不是抛异常。
2. ``resolve_contract_basis`` —— 合同计价依据交接。只承认「已确认」合同，
   并把合同身份（id、登记编号、原文单价、单位、版本）与解析出的数值绑定为
   同一个 ``ContractBasis``；结算把它作为快照写入账单，保证同一次计费的
   金额与采用的合同依据同源、一致，且后续合同更正不会改写已出账金额。

本模块只处理传入的行数据，不依赖 store / FastAPI，便于服务层与测试共用。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# 单位标记按「长 / 特异」优先排列；解析时把这些标记全部移除。
# 前三项都是「每吨」写法（含全角斜杠与中文读法），最后一项是纯「元」。
UNIT_TOKENS: tuple[str, ...] = ("元/吨", "元／吨", "元每吨", "元")
PER_TON_TOKENS: tuple[str, ...] = ("元/吨", "元／吨", "元每吨")

CONFIRMED_STATUS = "已确认"


class AmountReading(float):
    """金额/单价文本的解释结果。

    本身就是解析出的数值（无法解析时为 ``0.0``），因此可以直接当 float
    使用（``parse_unit_price("90元") == 90.0``）；同时携带解释元数据：
    原始写法、去单位数字文本、规范单位、是否按吨、是否有效。这样无论调用方
    把共用解释当作「返回数值的解析函数」还是「带依据信息的读数」使用，
    口径都只有一份。
    """

    __slots__ = ("raw", "number_text", "amount", "unit", "per_ton", "valid")

    def __new__(
        cls,
        value: float,
        *,
        raw: str,
        number_text: str,
        amount: float | None,
        unit: str,
        per_ton: bool,
        valid: bool,
    ) -> "AmountReading":
        obj = float.__new__(cls, value)
        obj.raw = raw
        obj.number_text = number_text
        obj.amount = amount
        obj.unit = unit
        obj.per_ton = per_ton
        obj.valid = valid
        return obj

    def to_dict(self) -> dict[str, Any]:
        return {
            "原文": self.raw,
            "数值文本": self.number_text,
            "金额": self.amount,
            "单位": self.unit,
            "按吨计价": self.per_ton,
            "有效": self.valid,
        }

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"AmountReading(amount={self.amount!r}, unit={self.unit!r}, "
            f"valid={self.valid}, raw={self.raw!r})"
        )


def _raw_to_text(raw: Any) -> str:
    """把任意存储值转成解析文本；与历史 ``str(value)`` 口径保持一致。"""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    return str(raw)


def parse_amount(raw: Any) -> AmountReading:
    """解释金额/单价文本，永不抛异常。

    数值提取沿用历史口径：移除 ``元/吨``、``元`` 等单位标记并去除空白后
    交给 ``float``。额外兼容 ``元每吨`` 与全角 ``元／吨`` 两种写法，
    对历史已支持的输入（裸数字、``元``、``元/吨``）结果不变。
    """
    original = _raw_to_text(raw)
    text = original.strip()
    per_ton = any(token in text for token in PER_TON_TOKENS)
    for token in UNIT_TOKENS:
        text = text.replace(token, "")
    text = text.strip()

    amount: float | None = None
    valid = False
    if text:
        try:
            amount = float(text)
            valid = True
        except (ValueError, TypeError):
            amount = None
            valid = False

    if per_ton:
        unit = "元/吨"
    elif "元" in original:
        unit = "元"
    else:
        unit = ""

    return AmountReading(
        amount if amount is not None else 0.0,
        raw=original,
        number_text=text,
        amount=amount,
        unit=unit,
        per_ton=per_ton,
        valid=valid,
    )


# 领域语义别名：运费单价解析与通用金额解释是同一套口径。
parse_unit_price = parse_amount
parse_freight_price = parse_amount
parse_price = parse_amount
interpret_price = parse_amount


def price_value(raw: Any, default: float = 0.0) -> float:
    """历史调用点的数值提取便捷函数：解析失败回退 ``default``（旧三处均回退 0.0）。"""
    reading = parse_amount(raw)
    if reading.valid and reading.amount is not None:
        return reading.amount
    return default


@dataclass(frozen=True)
class ContractBasis:
    """合同计价依据：一次计费实际采用的那份合同及其单价解释。"""

    carrier: str
    contract_id: int | None
    contract_no: str
    """合同登记编号（如 CONT-0002），是核对来源的原号。"""

    price_raw: str
    """合同档案中保存的运费单价原文，单位写法保持不变。"""

    amount: float
    """解析出的单价数值；来源无效时为 0.0。"""

    unit: str
    """规范计价单位（``元/吨`` / ``元`` / ``""``）。"""

    per_ton: bool
    status: str
    version: str
    valid: bool
    """依据是否可用：合同已确认且单价能解析为正数。"""

    row: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)
    """原签约资料行（仅服务层内部使用，不写入账单快照）。"""

    def to_snapshot(self) -> dict[str, Any]:
        """生成随账单持久化的依据快照。

        账单写入时把金额与依据快照放在同一次落库中；之后合同档案的更正
        只影响新账单，老账单仍可凭快照与原合同号复算、核对。
        """
        return {
            "承运商": self.carrier,
            "合同id": self.contract_id,
            "合同编号": self.contract_no,
            "登记编号": self.contract_no,
            "运费单价": self.price_raw,
            "单价数值": self.amount,
            "计价单位": self.unit,
            "按吨计价": self.per_ton,
            "合同状态": self.status,
            "生效版本": self.version,
            "有效": self.valid,
        }


def contract_matches_carrier(row: dict[str, Any], carrier: str) -> bool:
    """承运商精确匹配（去除首尾空白），避免把别家合同价带进账单。"""
    return str(row.get("承运商", "") or "").strip() == str(carrier or "").strip()


def confirmed_contract_rows(rows: list[dict[str, Any]], carrier: str) -> list[dict[str, Any]]:
    """该承运商名下所有「已确认」合同，按档案存储顺序（id 递增）排列。"""
    return [
        row
        for row in rows
        if contract_matches_carrier(row, carrier) and row.get("status") == CONFIRMED_STATUS
    ]


def basis_from_contract_row(row: dict[str, Any], carrier: str | None = None) -> ContractBasis:
    """把一条合同记录解释为计价依据。"""
    reading = parse_amount(row.get("运费单价", "0"))
    amount = reading.amount if reading.valid and reading.amount is not None else 0.0
    resolved_carrier = carrier or str(row.get("承运商", "") or "")
    return ContractBasis(
        carrier=resolved_carrier,
        contract_id=row.get("id"),
        contract_no=str(row.get("登记编号", "") or ""),
        price_raw=reading.raw,
        amount=amount,
        unit=reading.unit,
        per_ton=reading.per_ton,
        status=str(row.get("status", "") or ""),
        version=str(row.get("生效版本", "") or ""),
        valid=row.get("status") == CONFIRMED_STATUS and reading.valid and amount > 0,
        row=dict(row),
    )


def resolve_contract_basis(
    rows: list[dict[str, Any]],
    carrier: str,
    *,
    preference: str = "latest",
) -> ContractBasis | None:
    """解析承运商当前采用的合同计价依据。

    只在「已确认」合同中选择（沿用合同查询的既有用途）：

    * ``preference="latest"``（结算出账默认）：取档案中最后一份已确认合同，
      即最新登记/确认的合同或单价更正，保证 100 元更正提交后重投的申请
      按新依据出账；
    * ``preference="first"``（兼容旧 ``get_unit_price``）：取第一份已确认合同。

    没有已确认合同时返回 ``None``；有已确认合同但单价缺失/不可解析时仍返回
    带 ``valid=False`` 的依据，由调用方向会计/采购明示「依据待人工补核」。
    """
    candidates = confirmed_contract_rows(rows, carrier)
    if not candidates:
        return None
    row = candidates[-1] if preference == "latest" else candidates[0]
    return basis_from_contract_row(row, carrier)


def explain_basis_status(rows: list[dict[str, Any]], carrier: str) -> dict[str, Any]:
    """说明某承运商当前计费依据是否就绪，供受理重试与查询界面展示。"""
    matches = [row for row in rows if contract_matches_carrier(row, carrier)]
    if not matches:
        return {
            "ready": False,
            "reason": f"承运商「{carrier}」没有合同档案，缺少合同计价依据",
            "basis": None,
        }
    confirmed = [row for row in matches if row.get("status") == CONFIRMED_STATUS]
    if not confirmed:
        statuses = "、".join(
            dict.fromkeys(str(row.get("status", "未知")) for row in matches)
        )
        return {
            "ready": False,
            "reason": f"承运商「{carrier}」的合同尚未确认（当前状态：{statuses}），计费依据仍待确认",
            "basis": None,
        }
    basis = resolve_contract_basis(rows, carrier, preference="latest")
    if basis is None:
        return {"ready": False, "reason": "未找到已确认合同", "basis": None}
    if not basis.valid:
        return {
            "ready": False,
            "reason": (
                f"合同 {basis.contract_no or basis.contract_id} 的运费单价原文"
                f"「{basis.price_raw or '缺失'}」无法解析为有效正数，尚需人工补核"
            ),
            "basis": basis,
        }
    return {
        "ready": True,
        "reason": f"已确认合同 {basis.contract_no} 的单价 {basis.price_raw} 可作为计费依据",
        "basis": basis,
    }


def basis_from_snapshot(snapshot: Any, carrier: str = "") -> ContractBasis | None:
    """从账单上持久化的依据快照重建 ``ContractBasis``（历史账单复算用）。"""
    if not isinstance(snapshot, dict) or not snapshot:
        return None
    try:
        amount = float(snapshot.get("单价数值") or 0.0)
    except (ValueError, TypeError):
        amount = 0.0
    return ContractBasis(
        carrier=str(snapshot.get("承运商", "") or carrier),
        contract_id=snapshot.get("合同id"),
        contract_no=str(snapshot.get("合同编号") or snapshot.get("登记编号", "") or ""),
        price_raw=str(snapshot.get("运费单价", "") or ""),
        amount=amount,
        unit=str(snapshot.get("计价单位", "") or ""),
        per_ton=bool(snapshot.get("按吨计价", False)),
        status=str(snapshot.get("合同状态", CONFIRMED_STATUS) or CONFIRMED_STATUS),
        version=str(snapshot.get("生效版本", "") or ""),
        valid=bool(snapshot.get("有效", amount > 0)),
        row={},
    )
