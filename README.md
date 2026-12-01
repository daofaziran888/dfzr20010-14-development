# 体育赛事编排调度服务

赛程主管、裁判组和代表队通过调度服务管理比赛项目、场次编排、成绩录入和排名计算，确保每个赛项的赛程不冲突、成绩可溯源。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 器材批量调拨

器材准备在单件核验（`equipment_item`，每件器材独立编号、型号与来源）之上，提供按场次器材清单（`equipment_requirement`）批量办理的器材调拨单（`equipment_transfer`），供赛程发布查验：

- `POST /api/equipment-transfers`：一次提交可包含多个场次（整组调拨单），事务内统一占用库存。只有「来源=仓库、核验状态=已核验、型号与清单一致」的单件可被调拨；场地自带器材不计入仓库库存，场次调拨总数不超过已核验库存，同一器材编号不会分到两个场地。相同 `调拨单号` 重投幂等返回原单，不重复占用。
- `GET /api/equipment-transfers/{调拨单号}/holdings`：失败后凭原调拨号查询本次入库保留与已释放的器材编号，以及当前仓库可用库存。
- `POST /api/equipment-transfers/{调拨单号}/release`：释放占用库存，缺件默认按 `等待补货` 处理；需要显式指定时调用 `POST /api/equipment-transfers/{调拨单号}/release/policy`（body：`{"处理方式":"重新申请"}`）。已随赛程发布占用的调拨单不能释放。
- `GET /api/equipment-transfers/matches/{场次ID}/readiness`：发布前查验器材是否齐套，缺件时提示应等待补货还是重新申请。
- 场次发布接口（`POST /api/match_slot/{id}/actions`，动作 `发布赛程`）关联整组调拨单做硬校验：缺件不能发布；发布成功后调拨单转为 `已发布/已占用`，实际调拨数量长期保留。

```sh
curl -X POST http://127.0.0.1:8000/api/equipment-transfers -H 'Content-Type: application/json' \
  -d '{"调拨单号":"TRF-2026-001","调拨人":"刘调拨","场次IDs":[5,6],"缺件处理":"等待补货"}'
curl http://127.0.0.1:8000/api/equipment-transfers/matches/6/readiness
curl -X POST http://127.0.0.1:8000/api/equipment-transfers/TRF-2026-001/release/policy \
  -H 'Content-Type: application/json' -d '{"处理方式":"重新申请"}'
```
