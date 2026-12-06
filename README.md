# 矿产资源开采审批调度服务

接收矿区登记、开采方案与安全核查请求，分配可过期的审批租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 开采方案重审检索与储量复评

审核员按方案编号、矿种、评估年与原评估期限检索待重审方案，分页按申请轮次排序，
使用 `next_cursor` 翻页；同一方案编号的不同提交轮次以 `locator` 唯一定位。

```sh
# 检索：先按编号/矿种/评估期限过滤，再按申请轮次排序
curl 'http://127.0.0.1:8000/api/plan-reviews/plans?方案编号=PLAN-SC&矿种=钒钛磁铁矿&评估年=2024'
# 下一页：只需带游标；已选中的轮次可继续定位
curl 'http://127.0.0.1:8000/api/plan-reviews/plans?cursor=<next_cursor>&selected=<locator>'
# 查验某轮次的储量依据（到期后仍可按 locator 定位）
curl 'http://127.0.0.1:8000/api/plan-reviews/plan?locator=<locator>'

# 启动一轮储量复查，得到办理批次号；scope=snapshot 以启动范围为准，live 补入新符合轮次
curl -X POST http://127.0.0.1:8000/api/plan-reviews/batches -H 'Content-Type: application/json' \
  -d '{"scope":"snapshot","filters":{"方案编号":"PLAN-SC"}}'
# 用批次号继续翻页
curl 'http://127.0.0.1:8000/api/plan-reviews/batches/<batch_id>?cursor=<next_cursor>'
# 储量评估端只提交批次号与原筛选；重复提交幂等，不会给同一轮次再派工单
curl -X POST http://127.0.0.1:8000/api/plan-reviews/batches/<batch_id>/accept \
  -H 'Content-Type: application/json' -d '{"filters":{"方案编号":"PLAN-SC"}}'
curl 'http://127.0.0.1:8000/api/plan-reviews/work-orders?batch_id=<batch_id>'
```

`snapshot` 批次在启动时冻结候选集合：浏览期间新确认的 P2 不进入本轮，但下一轮
检索/批次仍可选中它；`live` 批次则在受理时把仍然符合原筛选的 P2 补入本轮并实际
创建工单。连续翻页使用 `(申请轮次, 方案编号, 提交记录 id)` 键集游标，确认结果插入
同一排序位置不会造成对象重复。

