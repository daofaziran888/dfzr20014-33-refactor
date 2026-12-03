"""``app.services.price`` 兼容入口：共用金额解释的另一个自然模块名。

实际实现见 :mod:`app.services.pricing`，两处入口指向同一对象，
不会产生两套解析口径。
"""
from __future__ import annotations

from app.services.pricing import (
    AmountReading,
    ContractBasis,
    parse_amount,
    parse_freight_price,
    parse_price,
    parse_unit_price,
    price_value,
    resolve_contract_basis,
)

__all__ = [
    "AmountReading",
    "ContractBasis",
    "parse_amount",
    "parse_freight_price",
    "parse_price",
    "parse_unit_price",
    "price_value",
    "resolve_contract_basis",
]
