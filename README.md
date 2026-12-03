# 物流承运商招标调度服务

货主发布运输需求，承运商参与竞标报价，系统根据报价时效和运力评分自动匹配中标方并生成调度指令，衔接电子运单和签收对账。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

## 框架合同运费的统一金额解释与结算出账

合同单价的文本解释（`6500元/吨`、`90元`、`100元每吨`、裸数字等）与「合同计价依据」解析统一收拢在 `backend/app/services/pricing.py`，签约登记校验（`ContractShipService._validate_business`）、合同查询（`get_unit_price` / `basis_report`）和结算（`SettlementService`）共用同一口径：只采用承运商名下「已确认」合同并精确匹配承运商，已保存的单位写法原样保留。

结算出账以会计原受理号为幂等键，受理台账与账单都持久化在 `backend/runtime/workbench.sqlite3`，服务重启后仍可核对「原受理已出账还是仍需计费」：

```sh
# 按当前合同依据试算（不写账单），可观察重启前“已解析 90 元”的状态
curl "http://127.0.0.1:8000/api/settlement/preview?承运商=顺达物流&结算周期=2026-11"

# 合同档案提交 100 元更正（登记新的已确认更正合同，原合同保留）
curl -X POST http://127.0.0.1:8000/api/contract_ship/corrections \
  -H 'Content-Type: application/json' \
  -d '{"承运商":"顺达物流","运费单价":"100元"}'

# 会计凭原受理号提交/重投申请；同号重试返回原账单，不重复计费
curl -X POST http://127.0.0.1:8000/api/settlement/accept \
  -H 'Content-Type: application/json' \
  -d '{"受理编号":"ACPT-202611-001","承运商":"顺达物流","结算周期":"2026-11"}'

# 核对原受理状态、按原账单号复查老单（含合同来源与复算）
curl http://127.0.0.1:8000/api/settlement/accept/ACPT-202611-001
curl http://127.0.0.1:8000/api/settlement/bills/SETT-0001
# 逐份核对生效金额实际来自哪份合同，并列出缺少有效原始单价来源、需人工补核的老账
curl http://127.0.0.1:8000/api/settlement/audit
# 采购从原合同查询校对金额和单位
curl "http://127.0.0.1:8000/api/contract_ship/basis?承运商=顺达物流"
```

每张新账单都内嵌出账当时的 `合同计价依据` 快照（合同 id、登记编号、单价原文、数值、单位、版本），同一次计费写入的金额与依据同源一致；后续合同更正只影响新账单，已过账老单仍按原签约资料复算。情景回归见 `backend/tests/test_pricing_scenario.py`。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。
