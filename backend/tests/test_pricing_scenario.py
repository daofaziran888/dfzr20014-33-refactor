"""框架合同运费「共享金额解释 + 合同计价依据交接」的端到端情景测试。

覆盖任务叙述的完整链路：

* 签约登记 / 合同查询 / 结算三处共用同一金额解释，元和元每吨等写法口径不变；
* 只采用已确认合同，且精确匹配承运商，别家合同价不会带进账单；
* 已保存的单位写法与缺失值按原口径读写；
* 重启（新服务实例 + 同一 sqlite 档案）后，凭原受理号重试可核对
  「已出账 / 仍需计费」，同号重试幂等不重复出账；
* 旧合同读到 90 尚未写账单时重启，提交 100 元更正后重投原申请，新账单
  按 100 元更正合同出账，而重启前已过账的老单仍按原合同 90 元复算；
* 每份生效金额都能核对实际来源合同；缺少有效原始单价来源的老账被识别为
  需人工补核。
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


class PricingScenarioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "test.sqlite3")
        self._old_db_env = os.environ.get("WORKBENCH_DB")
        os.environ["WORKBENCH_DB"] = self.db_path
        from app.store import store, _txn_ctx
        _txn_ctx.set(None)
        store.path = Path(self.db_path)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        from app.seed import SEED_ROWS
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )
        # 受理台账表由结算服务在首次受理时创建；这里显式确认它落在同一档案库。

    def tearDown(self):
        from app.store import _txn_ctx
        _txn_ctx.set(None)
        if self._old_db_env is None:
            os.environ.pop("WORKBENCH_DB", None)
        else:
            os.environ["WORKBENCH_DB"] = self._old_db_env
        self.tmp.cleanup()

    # ── 共享金额解释：历史口径不变 ──

    def test_shared_parser_keeps_legacy_inputs(self):
        from app.services.pricing import parse_unit_price, price_value

        cases = {
            "6500元/吨": 6500.0,
            "6000元": 6000.0,
            "6000": 6000.0,
            "90元": 90.0,
            "90": 90.0,
            "100元/吨": 100.0,
            "100元每吨": 100.0,
            "100元／吨": 100.0,
            "  90.5 元 ": 90.5,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                reading = parse_unit_price(raw)
                self.assertTrue(reading.valid, raw)
                self.assertAlmostEqual(reading.amount, expected)
                self.assertEqual(price_value(raw), expected)
                # 读数本身即数值，兼容直接把解析函数当 float 提取器的用法。
                self.assertAlmostEqual(float(reading), expected)
                self.assertEqual(reading, expected)

        for bad in ("", "abc", "元/吨", None):
            with self.subTest(raw=bad):
                self.assertFalse(parse_unit_price(bad).valid)
                self.assertEqual(price_value(bad, 0.0), 0.0)

        # 单位识别供采购校对，但原文始终保留。
        self.assertTrue(parse_unit_price("90元/吨").per_ton)
        self.assertEqual(parse_unit_price("90元/吨").unit, "元/吨")
        self.assertEqual(parse_unit_price("90元").unit, "元")
        self.assertEqual(parse_unit_price("90").unit, "")
        self.assertEqual(parse_unit_price("90元/吨").raw, "90元/吨")

    def test_registration_validation_messages_unchanged(self):
        from app.services.contract_ship import ContractShipService
        svc = ContractShipService()
        entry, missing = svc.create_entry({
            "承运商": "校验物流", "合同期限": "2026全年", "运费单价": "abc",
        })
        self.assertIsNone(entry)
        self.assertIn("运费单价必须为有效数字", missing[0])

        entry, missing = svc.create_entry({
            "承运商": "校验物流", "合同期限": "2026全年", "运费单价": "0元",
        })
        self.assertIsNone(entry)
        self.assertIn("运费单价必须大于0", missing[0])

        # 合法的元 / 元每吨写法原样保存，不被规范化改写。
        entry, missing = svc.create_entry({
            "承运商": "写法物流", "合同期限": "2026全年", "运费单价": "90元每吨",
        })
        self.assertEqual(missing, [])
        self.assertEqual(entry["运费单价"], "90元每吨")
        self.assertTrue(entry["登记编号"].startswith("CONT-"))

    def test_contract_query_uses_confirmed_only_and_carrier_exact_match(self):
        from app.services.contract_ship import ContractShipService
        svc = ContractShipService()
        # 种子：顺达 6500 已确认、快捷 6000 已确认、通运 5500 待确认。
        self.assertEqual(svc.get_unit_price("顺达物流"), 6500.0)
        self.assertEqual(svc.get_unit_price("快捷货运"), 6000.0)
        self.assertEqual(svc.get_unit_price("通运物流"), 0.0)  # 未确认合同不作依据
        self.assertEqual(svc.get_unit_price("不存在的承运商"), 0.0)

        basis = svc.get_contract_basis("快捷货运")
        self.assertIsNotNone(basis)
        self.assertEqual(basis.contract_no, "CONT-0002")
        self.assertEqual(basis.amount, 6000.0)
        self.assertTrue(basis.valid)
        report = svc.basis_report("通运物流")
        self.assertFalse(report["依据就绪"])
        self.assertIn("尚未确认", report["说明"])

    # ── 主情景：90 解析未写账 → 重启 → 100 更正 → 原受理重投 → 复查老账 ──

    def test_restart_correction_replay_and_provenance(self):
        from app.services.contract_ship import ContractShipService
        from app.services.settlement import SettlementService
        from app.store import store

        carrier = "恒通月结"
        contract_svc = ContractShipService()
        settle_svc = SettlementService()

        # 1) 旧合同：90 元（元写法），签订确认。
        old_ct, missing = contract_svc.create_entry({
            "承运商": carrier, "合同期限": "2026-01-01至2026-12-31",
            "运费单价": "90元", "结算方式": "月结",
            "登记编号": "CONT-HT-OLD",
        })
        self.assertEqual(missing, [])
        old_ct = contract_svc.run_action(old_ct["id"], "签订合同")[0]
        self.assertEqual(old_ct["status"], "已确认")
        old_contract_no = old_ct["登记编号"]
        self.assertEqual(old_contract_no, "CONT-HT-OLD")

        # 别家合同价 999，用于证明不会串价。
        other, _ = contract_svc.create_entry({
            "承运商": "别家物流", "合同期限": "2026全年",
            "运费单价": "999元/吨", "结算方式": "月结",
        })
        contract_svc.run_action(other["id"], "签订合同")

        # 2) 上次已经过账的老单（2026-10 周期），凭旧合同 90 出账并确认过账。
        old_accept = "ACPT-HT-202610"
        old_result = settle_svc.accept_settlement(old_accept, carrier, "2026-10")
        self.assertTrue(old_result["ok"], old_result)
        self.assertFalse(old_result["replayed"])
        old_bill = old_result["entry"]
        self.assertEqual(old_bill["运费总额"], "90.00元")  # 种子库恰有 1 张已确认运单
        self.assertEqual(old_bill["合同编号"], old_contract_no)
        self.assertEqual(old_bill["合同计价依据"]["单价数值"], 90.0)
        old_bill_id = old_bill["id"]
        old_bill_no = old_bill["登记编号"]
        posted, msg = settle_svc.run_action(old_bill_id, "生成结算")
        self.assertIsNotNone(posted, msg)
        self.assertEqual(posted["status"], "已确认")

        # 3) 本月月结：已凭旧合同解析到 90，但保存账单前“服务重启”。
        #    重启在本测试中体现为：丢弃服务实例/事务上下文，档案仍在 sqlite 文件。
        preview_before = SettlementService().preview_billing(carrier, "2026-11")
        self.assertTrue(preview_before["依据就绪"])
        self.assertEqual(preview_before["单价数值"], 90.0)
        self.assertEqual(preview_before["运费总额"], "90.00元")
        # 此时本月受理号尚未形成账单。
        pending_status = SettlementService().acceptance_status("ACPT-HT-202611")
        self.assertEqual(pending_status["状态"], "未受理")
        self.assertFalse(pending_status["已出账"])

        # 模拟进程重启：新服务实例、清空 ContextVar，数据库文件与台账保留。
        from app.store import _txn_ctx
        _txn_ctx.set(None)
        contract_svc = ContractShipService()
        settle_svc = SettlementService()
        with closing(sqlite3.connect(self.db_path)) as conn:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("settlement_acceptances", tables)
        self.assertIsNotNone(settle_svc._ledger_get(old_accept))

        # 4) 合同档案提交 100 元更正（新更正合同，直接确认；原文写法保留）。
        corrected, missing = contract_svc.submit_correction(carrier, "100元")
        self.assertEqual(missing, [])
        self.assertEqual(corrected["status"], "已确认")
        self.assertEqual(corrected["运费单价"], "100元")
        self.assertEqual(corrected["生效版本"], "v2")
        new_contract_no = corrected["登记编号"]
        self.assertNotEqual(new_contract_no, old_contract_no)

        # 采购侧从原合同查询校对：当前依据已是 100 元更正合同，单位为元。
        report = contract_svc.basis_report(carrier)
        self.assertTrue(report["依据就绪"])
        self.assertEqual(report["合同计价依据"]["合同编号"], new_contract_no)
        self.assertEqual(report["合同计价依据"]["单价数值"], 100.0)
        self.assertEqual(report["合同计价依据"]["运费单价"], "100元")
        old_contract_row = contract_svc.find_by_number(old_contract_no)
        self.assertIsNotNone(old_contract_row)
        self.assertEqual(old_contract_row["运费单价"], "90元")  # 原签约资料未被改写

        # 5) 重投会计原申请（同一受理号 ACPT-HT-202611）→ 按 100 出账。
        result = settle_svc.accept_settlement("ACPT-HT-202611", carrier, "2026-11")
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["replayed"])
        new_bill = result["entry"]
        self.assertEqual(new_bill["运费总额"], "100.00元")
        self.assertEqual(new_bill["受理编号"], "ACPT-HT-202611")
        self.assertEqual(new_bill["合同编号"], new_contract_no)
        self.assertEqual(new_bill["合同计价依据"]["单价数值"], 100.0)
        self.assertEqual(new_bill["合同计价依据"]["合同编号"], new_contract_no)
        # 金额与依据来自同一次写入的同一 snapshot。
        self.assertAlmostEqual(
            new_bill["运单数量"] * new_bill["合同计价依据"]["单价数值"],
            float(str(new_bill["运费总额"]).replace("元", "")), places=2,
        )

        # 6) 会计重试同一原受理号 → 核对到已出账，返回原账单，不新增账单。
        retry = settle_svc.accept_settlement("ACPT-HT-202611", carrier, "2026-11")
        self.assertTrue(retry["ok"])
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["entry"]["id"], new_bill["id"])
        status = settle_svc.acceptance_status("ACPT-HT-202611")
        self.assertTrue(status["已出账"])
        self.assertEqual(status["账单编号"], new_bill["登记编号"])
        billed_for_accept = [
            r for r in store.rows("settlement")
            if str(r.get("受理编号") or "") == "ACPT-HT-202611"
        ]
        self.assertEqual(len(billed_for_accept), 1)

        # 旧受理号同样可核对为已出账。
        old_status = settle_svc.acceptance_status(old_accept)
        self.assertTrue(old_status["已出账"])
        self.assertEqual(old_status["账单编号"], old_bill_no)

        # 7) 用老账单原号复查已经过账的旧账：仍是 90 + 旧合同来源。
        old_lookup = settle_svc.find_bill_by_number(old_bill_no)
        self.assertIsNotNone(old_lookup)
        self.assertEqual(old_lookup["id"], old_bill_id)
        self.assertEqual(old_lookup["运费总额"], "90.00元")
        self.assertEqual(old_lookup["合同编号"], old_contract_no)
        old_verify = settle_svc.verify_settlement_row(old_lookup)
        self.assertTrue(old_verify["金额一致"], old_verify["问题明细"])
        self.assertEqual(old_verify["合同编号"], old_contract_no)
        self.assertAlmostEqual(old_verify["复算数值"], 90.0)

        # 8) 全量来源核对：每份生效金额 → 各自合同，互不串价。
        audit = settle_svc.audit_provenance()
        by_no = {item["登记编号"]: item for item in audit["明细"]}
        new_verify = by_no[new_bill["登记编号"]]
        self.assertEqual(new_verify["合同编号"], new_contract_no)
        self.assertTrue(new_verify["金额一致"])
        self.assertAlmostEqual(new_verify["复算数值"], 100.0)
        self.assertEqual(by_no[old_bill_no]["合同编号"], old_contract_no)
        # 别家 999 合同没有被任何恒通账单采用。
        ht_items = [i for i in audit["明细"] if i["承运商"] == carrier]
        self.assertTrue(ht_items)
        for item in ht_items:
            self.assertNotEqual(item["合同编号"], other["登记编号"])

    # ── 依据未就绪：不写账单且状态清晰，补确认后同号重试可出账 ──

    def test_pending_basis_is_visible_and_retry_bills_after_confirmation(self):
        from app.services.contract_ship import ContractShipService
        from app.services.settlement import SettlementService

        carrier = "待确认承运商"
        svc = SettlementService()
        result = svc.accept_settlement("ACPT-PENDING-1", carrier, "2026-12")
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "依据待确认")
        self.assertIsNone(result["entry"])
        status = svc.acceptance_status("ACPT-PENDING-1")
        self.assertFalse(status["已出账"])
        self.assertEqual(status["状态"], "依据待确认")
        self.assertIn("没有合同档案", status["原因"])
        # 没有产生任何该受理号账单。
        self.assertIsNone(svc._find_bill_by_acceptance("ACPT-PENDING-1"))

        # 合同档案补登记但尚未确认 → 仍待确认。
        ct, _ = ContractShipService().create_entry({
            "承运商": carrier, "合同期限": "2026全年", "运费单价": "80元/吨",
        })
        result2 = svc.accept_settlement("ACPT-PENDING-1", carrier, "2026-12")
        self.assertFalse(result2["ok"])
        self.assertIn("尚未确认", result2["message"])

        # 合同签订确认后，原受理号重试即出账（取到 80）。
        ContractShipService().run_action(ct["id"], "签订合同")
        result3 = svc.accept_settlement("ACPT-PENDING-1", carrier, "2026-12")
        self.assertTrue(result3["ok"], result3)
        self.assertFalse(result3["replayed"])
        self.assertEqual(result3["entry"]["运费总额"], "80.00元")
        self.assertEqual(result3["basis"]["单价数值"], 80.0)
        replay = svc.accept_settlement("ACPT-PENDING-1", carrier, "2026-12")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["entry"]["id"], result3["entry"]["id"])

    # ── 老账缺少有效原始单价来源 → 审计识别为人工补核 ──

    def test_audit_detects_legacy_rows_missing_valid_source(self):
        from app.services.settlement import SettlementService
        from app.store import store

        svc = SettlementService()
        audit = svc.audit_provenance()
        by_no = {item["登记编号"]: item for item in audit["明细"]}

        # 种子 SETT-0003（通运物流）关联的 CONT-0003 仅「待确认」，
        # 属于缺少有效原始单价来源的老账。
        legacy = by_no["SETT-0003"]
        self.assertTrue(legacy["需人工补核"])
        self.assertTrue(any("缺少有效原始单价来源" in p for p in legacy["问题明细"]))

        # 种子 SETT-0001（快捷货运，3 单 × 6000 = 18000）可用原合同复算一致。
        sett1 = by_no["SETT-0001"]
        self.assertEqual(sett1["合同编号"], "CONT-0002")
        self.assertTrue(sett1["金额一致"])
        self.assertAlmostEqual(sett1["复算数值"], 18000.0)

        # 手工登记的老账，承运商名下根本没有合同 → 同样被识别。
        generic, missing = svc.create_entry({
            "结算周期": "2026-09", "运单数量": 2, "运费总额": "500元",
            "负责人": "无合同老承运商", "登记编号": "SETT-LEGACY-9",
        })
        self.assertEqual(missing, [])
        report = svc.verify_settlement_row(generic)
        self.assertTrue(report["需人工补核"])
        self.assertIsNone(report["合同编号"])

        audit2 = svc.audit_provenance()
        manual_numbers = {item["登记编号"] for item in audit2["需人工补核"]}
        self.assertIn("SETT-0003", manual_numbers)
        self.assertIn("SETT-LEGACY-9", manual_numbers)
        # 审计不修改任何原始账单。
        self.assertEqual(
            store.find("settlement", generic["id"])["运费总额"], "500元"
        )

    # ── 更正继承缺失结算方式时的兜底 ──

    def test_correction_falls_back_when_original_mode_missing(self):
        from app.services.contract_ship import ContractShipService
        svc = ContractShipService()
        # 原合同未填可选的结算方式（intake 会 exclude_none，服务层亦允许缺失）。
        ct, missing = svc.create_entry({
            "承运商": "无方式物流", "合同期限": "2026全年", "运费单价": "90",
        })
        self.assertEqual(missing, [])
        svc.run_action(ct["id"], "签订合同")
        corrected, miss = svc.submit_correction("无方式物流", "100元")
        self.assertEqual(miss, [])
        self.assertIsNotNone(corrected)
        self.assertEqual(corrected["status"], "已确认")
        self.assertEqual(corrected["结算方式"], "月结")  # 安全默认，不出现 "None"
        self.assertEqual(corrected["运费单价"], "100元")
        basis = svc.basis_report("无方式物流")
        self.assertTrue(basis["依据就绪"])
        self.assertEqual(basis["合同计价依据"]["单价数值"], 100.0)

    # ── compute_settlement 历史契约保持 ──

    def test_compute_settlement_caliber_unchanged_with_yuan_input(self):
        from app.services.contract_ship import ContractShipService
        from app.services.settlement import SettlementService

        ct, _ = ContractShipService().create_entry({
            "承运商": "口径物流", "合同期限": "2026全年", "运费单价": "90元",
        })
        ContractShipService().run_action(ct["id"], "签订合同")
        result = SettlementService().compute_settlement("口径物流", "2026-12")
        self.assertIsNotNone(result)
        # 种子库有 1 张已确认运单：1 × 90 = 90.00 元。
        self.assertEqual(result["运费总额"], "90.00元")
        self.assertEqual(result["运单数量"], 1)
        self.assertEqual(result["合同编号"], ct["登记编号"])


if __name__ == "__main__":
    unittest.main()
