"""运费结算领域服务：按合同计价依据汇总运单费用并完成出账。

金额解释与合同依据解析统一使用 :mod:`app.services.pricing`。除保留原
``compute_settlement`` 口径（已确认运单数 × 合同单价，两位小数，
``f"{amount:.2f}元"``）外，新增以「原受理号」为键的受理出账流程：

* ``preview_billing`` —— 只解析合同依据并试算，不写账单（对应“已读到
  90 元、尚未保存账单”的重启前状态）；
* ``accept_settlement`` —— 会计凭原受理号重投申请的入口。受理台账持久化在
  同一 sqlite 库的 ``settlement_acceptances`` 表，服务重启后仍可核对；
  同一受理号重试时，已出账返回原账单（不重复计费），未出账则按当前最新
  已确认合同依据出账；
* 账单写入时把 ``ContractBasis`` 快照与金额放在同一次落库中，保证
  「同一次计费写入的金额和采用的合同依据必须一致」；
* ``acceptance_status`` / ``find_bill_by_number`` 支持按原受理号、原账单号
  复查；``audit_provenance`` / ``verify_settlement_row`` 逐份核对生效金额
  实际来自哪份合同，并识别缺少有效原始单价来源、需人工补核的老账明细。
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import sqlite3
from pathlib import Path
from typing import Any

from app.services.base import BaseModuleService
from app.services.pricing import (
    ContractBasis,
    basis_from_snapshot,
    explain_basis_status,
    parse_amount,
    parse_unit_price,
    resolve_contract_basis,
)
from app.store import store

# 共享金额解释在结算模块的再导出，便于历史调用点统一从领域模块引用。
parse_freight_price = parse_unit_price


class SettlementService(BaseModuleService):
    MODULE = "settlement"
    ENTITY = "结算单"
    OPERATION_TERM = "生成结算"
    ACTION_HOLD = None
    LIST_FIELDS = ["结算周期", "运单数量", "运费总额", "对账状态", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["结算周期", "运单数量", "运费总额"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"生成结算": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    ACCEPTANCE_TABLE = "settlement_acceptances"

    # ── 共用计价口径 ──────────────────────────────────────────────

    @staticmethod
    def count_confirmed_waybills() -> int:
        """已确认运单计数——与历史 compute_settlement 的统计口径完全一致。"""
        return sum(1 for wb in store.rows("waybill") if wb.get("status") == "已确认")

    @staticmethod
    def _format_amount(total: float) -> str:
        return f"{round(total, 2):.2f}元"

    def compute_settlement(self, carrier_name: str, period: str) -> dict[str, Any] | None:
        """按承运商和结算周期汇总运单，乘以合同单价计算运费总额。

        签名与产出保持历史契约：返回新建结算单（含 ``运费总额`` 文本），
        测试以 ``assertIn("36000", str(result["运费总额"]))`` 锁定口径。
        单价来源改为共享合同计价依据（最新已确认合同），并随账单写入依据快照。
        """
        contract_rows = store.rows("contract_ship")
        basis = resolve_contract_basis(contract_rows, carrier_name, preference="latest")
        unit_price = basis.amount if basis is not None and basis.valid else 0.0
        dispatched = self.count_confirmed_waybills()
        total_amount = round(dispatched * unit_price, 2)

        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            entry_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            entry = {
                "id": entry_id,
                "结算周期": period,
                "运单数量": dispatched,
                "运费总额": self._format_amount(total_amount),
                "对账状态": "待对账",
                "登记编号": f"SETT-{entry_id:04d}",
                "负责人": carrier_name,
                "生效版本": "v1",
                "备注说明": f"承运商{carrier_name}周期{period}自动结算",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
                # 金额与合同依据同次落库，互相绑定、可追溯。
                "合同计价依据": basis.to_snapshot() if basis is not None else None,
                "合同编号": basis.contract_no if basis is not None else "",
                "单价数值": unit_price,
                "计价单位": basis.unit if basis is not None else "",
            }
            rows.append(entry)
            return entry

    # ── 受理台账（跨重启持久化）────────────────────────────────────

    def _ledger_connect(self) -> sqlite3.Connection:
        path = Path(store.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=10)
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {self.ACCEPTANCE_TABLE} (
                acceptance_no TEXT PRIMARY KEY,
                carrier TEXT NOT NULL,
                period TEXT NOT NULL,
                state TEXT NOT NULL,
                bill_id INTEGER,
                bill_no TEXT,
                basis_contract_no TEXT,
                amount_text TEXT,
                reason TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        return conn

    @staticmethod
    def _now() -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _ledger_get(self, acceptance_no: str) -> dict[str, Any] | None:
        with closing(self._ledger_connect()) as conn:
            cursor = conn.execute(
                f"SELECT * FROM {self.ACCEPTANCE_TABLE} WHERE acceptance_no=?",
                (acceptance_no,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            columns = [desc[0] for desc in cursor.description]
            return dict(zip(columns, row))

    def _ledger_upsert_received(
        self, acceptance_no: str, carrier: str, period: str
    ) -> None:
        now = self._now()
        with closing(self._ledger_connect()) as conn:
            conn.execute(
                f"""
                INSERT INTO {self.ACCEPTANCE_TABLE}
                    (acceptance_no, carrier, period, state, created_at, updated_at)
                VALUES (?, ?, ?, '待计费', ?, ?)
                ON CONFLICT(acceptance_no) DO UPDATE SET
                    carrier=excluded.carrier,
                    period=excluded.period,
                    state='待计费',
                    reason=NULL,
                    updated_at=excluded.updated_at
                """,
                (acceptance_no, carrier, period, now, now),
            )
            conn.commit()

    def _ledger_update_state(
        self,
        acceptance_no: str,
        state: str,
        *,
        reason: str | None = None,
        bill_id: int | None = None,
        bill_no: str | None = None,
        basis_contract_no: str | None = None,
        amount_text: str | None = None,
    ) -> None:
        with closing(self._ledger_connect()) as conn:
            conn.execute(
                f"""
                UPDATE {self.ACCEPTANCE_TABLE} SET
                    state=?, reason=?, bill_id=COALESCE(?, bill_id),
                    bill_no=COALESCE(?, bill_no),
                    basis_contract_no=COALESCE(?, basis_contract_no),
                    amount_text=COALESCE(?, amount_text),
                    updated_at=?
                WHERE acceptance_no=?
                """,
                (state, reason, bill_id, bill_no, basis_contract_no, amount_text,
                 self._now(), acceptance_no),
            )
            conn.commit()

    # ── 依据试算与受理出账 ─────────────────────────────────────────

    def preview_billing(self, carrier_name: str, period: str = "") -> dict[str, Any]:
        """按当前合同计价依据试算，不写任何账单。

        重启前“已经解析 90 元、还没写成账单”的状态即由此方法观察：
        返回的 ``单价数值`` / ``运费总额`` 来自当前生效合同，``basis_ready``
        标明依据是否已确认且有效。
        """
        report = explain_basis_status(store.rows("contract_ship"), carrier_name)
        basis: ContractBasis | None = report["basis"]
        dispatched = self.count_confirmed_waybills()
        unit_price = basis.amount if basis is not None and basis.valid else 0.0
        total = round(dispatched * unit_price, 2)
        return {
            "承运商": carrier_name,
            "结算周期": period,
            "运单数量": dispatched,
            "单价数值": unit_price,
            "金额数值": total,
            "运费总额": self._format_amount(total),
            "依据就绪": report["ready"],
            "说明": report["reason"],
            "合同计价依据": basis.to_snapshot() if basis is not None else None,
        }

    def _find_bill_by_acceptance(self, acceptance_no: str) -> dict[str, Any] | None:
        number = str(acceptance_no or "").strip()
        if not number:
            return None
        return next(
            (row for row in store.rows(self.MODULE)
             if str(row.get("受理编号", "") or "").strip() == number),
            None,
        )

    def find_bill_by_number(self, number: str) -> dict[str, Any] | None:
        """按账单原号（登记编号）精确查询；也兼容按受理号查询。"""
        key = str(number or "").strip()
        if not key:
            return None
        rows = store.rows(self.MODULE)
        return next(
            (row for row in rows if str(row.get("登记编号", "") or "").strip() == key),
            next(
                (row for row in rows
                 if str(row.get("受理编号", "") or "").strip() == key),
                None,
            ),
        )

    def accept_settlement(
        self,
        acceptance_no: str,
        carrier_name: str,
        period: str,
        remark: str | None = None,
    ) -> dict[str, Any]:
        """会计凭原受理号提交/重投月结申请，按合同计价依据完成出账。

        返回统一结果字典：

        * 同受理号已出账 → ``ok=True, replayed=True, state='已出账'``，返回原账单；
        * 受理内容与台账冲突 → ``conflict=True``（路由映射 409）；
        * 合同依据未确认/无效 → ``ok=False, state='依据待确认'``，不写账单，
          台账记录待确认原因，重试时重新解析最新合同（含更正）；
        * 首次出账 → ``ok=True, replayed=False, state='已出账'``，账单与
          依据快照同源写入。
        """
        acceptance_no = str(acceptance_no or "").strip()
        carrier_name = str(carrier_name or "").strip()
        period = str(period or "").strip()
        if not acceptance_no or not carrier_name or not period:
            return {
                "ok": False, "conflict": False, "state": "参数缺失",
                "message": "受理编号、承运商、结算周期均不能为空",
                "acceptance_no": acceptance_no, "entry": None, "basis": None,
            }

        ledger = self._ledger_get(acceptance_no)
        if ledger is not None and (
            str(ledger.get("carrier", "")) != carrier_name
            or str(ledger.get("period", "")) != period
        ):
            return {
                "ok": False, "conflict": True, "state": "受理编号冲突",
                "message": (
                    f"受理号 {acceptance_no} 已用于承运商"
                    f"「{ledger.get('carrier')}」周期 {ledger.get('period')} 的申请，"
                    "不能改用于另一份申请"
                ),
                "acceptance_no": acceptance_no, "entry": None, "basis": None,
            }

        # 幂等核对一：账单上的受理编号（即使台账更新中断也能去重）。
        existing_bill = self._find_bill_by_acceptance(acceptance_no)
        if existing_bill is not None:
            self._ledger_mark_billed(acceptance_no, existing_bill)
            return self._accept_result(
                ok=True, replayed=True, state="已出账",
                message=(f"原受理号 {acceptance_no} 已经出账，"
                         f"账单 {existing_bill.get('登记编号')} 为原记录，不重复计费"),
                acceptance_no=acceptance_no, entry=existing_bill,
                basis=existing_bill.get("合同计价依据"),
            )

        # 幂等核对二：台账标记已出账但账单扫描未命中（按 id 再找一次）。
        if ledger is not None and ledger.get("state") == "已出账" and ledger.get("bill_id"):
            billed = store.find(self.MODULE, int(ledger["bill_id"]))
            if billed is not None:
                return self._accept_result(
                    ok=True, replayed=True, state="已出账",
                    message=(f"原受理号 {acceptance_no} 已经出账，"
                             f"账单 {billed.get('登记编号')} 为原记录，不重复计费"),
                    acceptance_no=acceptance_no, entry=billed,
                    basis=billed.get("合同计价依据"),
                )

        # 持久化受理回执：重启后仍能凭原受理号核对“已出账 / 仍需计费”。
        self._ledger_upsert_received(acceptance_no, carrier_name, period)

        preview = self.preview_billing(carrier_name, period)
        if not preview["依据就绪"]:
            reason = preview["说明"]
            self._ledger_update_state(acceptance_no, "依据待确认", reason=reason)
            return self._accept_result(
                ok=False, replayed=False, state="依据待确认",
                message=f"受理号 {acceptance_no} 尚未形成账单：{reason}",
                acceptance_no=acceptance_no, entry=None,
                basis=preview["合同计价依据"], preview=preview,
            )

        entry, created = self._write_bill(
            carrier_name, period, preview, acceptance_no, remark
        )
        if not created:
            self._ledger_mark_billed(acceptance_no, entry)
            return self._accept_result(
                ok=True, replayed=True, state="已出账",
                message=(f"原受理号 {acceptance_no} 已经出账，"
                         f"账单 {entry.get('登记编号')} 为原记录，不重复计费"),
                acceptance_no=acceptance_no, entry=entry,
                basis=entry.get("合同计价依据"),
            )

        self._ledger_mark_billed(acceptance_no, entry)
        basis_snapshot = preview["合同计价依据"] or {}
        return self._accept_result(
            ok=True, replayed=False, state="已出账",
            message=(
                f"受理号 {acceptance_no} 已按合同 {basis_snapshot.get('合同编号', '?')} "
                f"单价原文「{basis_snapshot.get('运费单价', '?')}」完成出账，"
                f"账单 {entry.get('登记编号')}，运费总额 {entry.get('运费总额')}"
            ),
            acceptance_no=acceptance_no, entry=entry,
            basis=entry.get("合同计价依据"), preview=preview,
        )

    @staticmethod
    def _accept_result(**kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("conflict", False)
        return kwargs

    def _write_bill(
        self,
        carrier_name: str,
        period: str,
        preview: dict[str, Any],
        acceptance_no: str,
        remark: str | None,
    ) -> tuple[dict[str, Any], bool]:
        """在单个 store 事务内追加账单；金额与依据快照取自同一份 preview。"""
        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            duplicate = next(
                (row for row in rows
                 if str(row.get("受理编号", "") or "").strip() == acceptance_no),
                None,
            )
            if duplicate is not None:
                return duplicate, False

            entry_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            snapshot = preview.get("合同计价依据") or {}
            contract_no = snapshot.get("合同编号", "")
            note = remark or (
                f"受理号{acceptance_no}：承运商{carrier_name}周期{period} "
                f"按合同{contract_no}单价{snapshot.get('运费单价', '')}出账"
            )
            entry = {
                "id": entry_id,
                "结算周期": period,
                "运单数量": preview["运单数量"],
                "运费总额": preview["运费总额"],
                "对账状态": "待对账",
                "登记编号": f"SETT-{entry_id:04d}",
                "负责人": carrier_name,
                "生效版本": "v1",
                "备注说明": note,
                "status": "草稿",
                "pending": True,
                "abnormal": False,
                # 受理与出账状态、同源合同依据快照。
                "受理编号": acceptance_no,
                "计费状态": "已出账",
                "合同计价依据": snapshot,
                "合同编号": contract_no,
                "单价数值": preview["单价数值"],
                "计价单位": snapshot.get("计价单位", ""),
            }
            rows.append(entry)
            return entry, True

    def _ledger_mark_billed(self, acceptance_no: str, bill: dict[str, Any]) -> None:
        snapshot = bill.get("合同计价依据") or {}
        self._ledger_update_state(
            acceptance_no,
            "已出账",
            bill_id=bill.get("id"),
            bill_no=bill.get("登记编号"),
            basis_contract_no=snapshot.get("合同编号") or bill.get("合同编号"),
            amount_text=bill.get("运费总额"),
        )

    def acceptance_status(self, acceptance_no: str) -> dict[str, Any]:
        """核对原受理号：已经出账（返回原账单）还是仍需计费/依据待确认。"""
        number = str(acceptance_no or "").strip()
        bill = self._find_bill_by_acceptance(number)
        ledger = self._ledger_get(number)

        if bill is None and ledger is not None and ledger.get("bill_id"):
            bill = store.find(self.MODULE, int(ledger["bill_id"]))

        if bill is not None:
            return {
                "受理编号": number,
                "状态": "已出账",
                "已出账": True,
                "账单编号": bill.get("登记编号"),
                "账单": bill,
                "合同计价依据": bill.get("合同计价依据"),
                "运费总额": bill.get("运费总额"),
                "说明": f"原受理号 {number} 已经出账，可凭账单号 {bill.get('登记编号')} 查询原单",
            }

        if ledger is not None:
            state = ledger.get("state", "待计费")
            return {
                "受理编号": number,
                "状态": state,
                "已出账": False,
                "承运商": ledger.get("carrier"),
                "结算周期": ledger.get("period"),
                "原因": ledger.get("reason"),
                "说明": (
                    f"原受理号 {number} 尚未形成账单"
                    + (f"：{ledger.get('reason')}" if ledger.get("reason") else "，仍需计费")
                ),
            }

        return {
            "受理编号": number,
            "状态": "未受理",
            "已出账": False,
            "说明": f"未查到受理号 {number} 的申请记录",
        }

    # ── 老账核对与来源审计 ───────────────────────────────────────

    @staticmethod
    def _coerce_count(value: Any) -> int:
        try:
            return int(float(str(value).strip()))
        except (ValueError, TypeError):
            return 0

    def verify_settlement_row(self, row: dict[str, Any]) -> dict[str, Any]:
        """逐份账单核对生效金额来自哪份合同，并按原签约资料复算。"""
        stored_reading = parse_amount(row.get("运费总额"))
        stored_total = stored_reading.amount if stored_reading.valid else None
        count = self._coerce_count(row.get("运单数量"))
        carrier = str(row.get("负责人", "") or "").strip()

        # 依据来源优先级：账单快照（出账时同源锁定）→ 按合同号/id 找原签约
        # 资料 → 按承运商匹配现行已确认合同。
        basis = basis_from_snapshot(row.get("合同计价依据"), carrier)
        if basis is not None:
            source = "账单快照"
        else:
            contract_rows = store.rows("contract_ship")
            cref: dict[str, Any] | None = None
            contract_no = row.get("合同编号")
            if contract_no:
                cref = next(
                    (c for c in contract_rows
                     if str(c.get("登记编号", "") or "") == str(contract_no)),
                    None,
                )
            if cref is None and row.get("合同id") is not None:
                cref = next(
                    (c for c in contract_rows if c.get("id") == row.get("合同id")),
                    None,
                )
            if cref is not None:
                basis = resolve_contract_basis([cref], carrier, preference="first")
                source = "原签约资料"
            else:
                basis = resolve_contract_basis(contract_rows, carrier, preference="latest")
                source = "现行已确认合同" if basis is not None and basis.valid else "无有效来源"

        issues: list[str] = []
        needs_manual = False
        recomputed: float | None = None

        if stored_total is None:
            needs_manual = True
            issues.append("账单运费总额原文无法解析为金额，尚需人工补核")

        if basis is None or not basis.valid:
            needs_manual = True
            if basis is not None and not basis.valid:
                issues.append(
                    f"关联合同 {basis.contract_no or basis.contract_id} 缺少有效原始单价来源"
                    f"（原文「{basis.price_raw or '缺失'}」），尚需人工补核"
                )
            else:
                reason = explain_basis_status(store.rows("contract_ship"), carrier)["reason"]
                issues.append(f"老账缺少有效原始单价来源：{reason}，尚需人工补核")
        else:
            recomputed = round(count * basis.amount, 2)
            if stored_total is not None and abs(stored_total - recomputed) > 0.01:
                issues.append(
                    f"结算金额 {stored_total:.2f}元 与合同 {basis.contract_no} "
                    f"单价复算 {recomputed:.2f}元 不一致，需人工核对"
                )

        amount_matches = (
            stored_total is not None
            and recomputed is not None
            and abs(stored_total - recomputed) <= 0.01
        )
        return {
            "id": row.get("id"),
            "登记编号": row.get("登记编号"),
            "受理编号": row.get("受理编号"),
            "承运商": carrier,
            "结算周期": row.get("结算周期"),
            "运单数量": count,
            "运费总额原文": row.get("运费总额"),
            "金额数值": stored_total,
            "依据来源": source,
            "合同id": basis.contract_id if basis is not None else None,
            "合同编号": basis.contract_no if basis is not None else None,
            "单价原文": basis.price_raw if basis is not None else None,
            "单价数值": basis.amount if basis is not None else None,
            "计价单位": basis.unit if basis is not None else None,
            "复算金额": self._format_amount(recomputed) if recomputed is not None else None,
            "复算数值": recomputed,
            "金额一致": amount_matches,
            "需人工补核": needs_manual,
            "问题明细": issues,
        }

    def audit_provenance(self) -> dict[str, Any]:
        """核对全部结算单：每份生效金额实际来自哪份合同、是否可复算、是否待补核。"""
        rows = store.rows(self.MODULE)
        details = [self.verify_settlement_row(row) for row in rows]
        manual = [
            {"id": item["id"], "登记编号": item["登记编号"], "问题明细": item["问题明细"]}
            for item in details if item["需人工补核"]
        ]
        return {
            "结算单总数": len(details),
            "金额一致数": sum(1 for item in details if item["金额一致"]),
            "需人工补核数": len(manual),
            "需人工补核": manual,
            "明细": details,
        }

    def recompute_entry(self, entry_id: int) -> dict[str, Any] | None:
        """按 id 加载结算单并用原签约资料/快照复算核对（路由用）。"""
        row = self.get_entry(entry_id)
        if row is None:
            return None
        return self.verify_settlement_row(row)

    # ── 接口别名：兼容不同调用方对同一交接职责的命名 ──
    submit_acceptance = accept_settlement
    process_acceptance = accept_settlement
    create_bill = accept_settlement
    settle_by_acceptance = accept_settlement
    billing_preview = preview_billing
    get_acceptance_status = acceptance_status
    check_acceptance = acceptance_status
    acceptance_state = acceptance_status
    get_bill_by_number = find_bill_by_number
    provenance_audit = audit_provenance
    audit_provenance_rows = audit_provenance
    reconcile_provenance = audit_provenance
