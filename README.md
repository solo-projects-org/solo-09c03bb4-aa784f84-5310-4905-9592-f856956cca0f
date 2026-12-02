# 纸机单场试车：蒸汽流量 / 出纸含水率 滞后相关分析

FastAPI + SQLite 服务，用于单场试车（一次建档 = 一个 `trial_id`）的分析接口。

## 功能

- **建档**：`POST /trials` 设置最大滞后 `max_lag`（1～30 分钟）。
- **读数**：`PUT /trials/{id}/readings` 一次可提交两路分钟读数，同一请求既是补录、改值，也是标缺测（`missing: true`）。
- **配对规则**：含水率时刻 `t` 只有在其自身及前 `1..L` 分钟的蒸汽流量都齐全时入样；同一批样本用于所有滞后档，因此各档共用同一个样本数。
- **分析**：`GET /trials/{id}/analysis` 只读摘要表，返回共用样本数和每档 Pearson 系数；样本数 < 2 或任一列为常量时该档为 `null`（常量按读取值逐个比较，只有完全相同的浮点数才算恒定；可区分的微小波动照常计算）。
- **增量回读**：补录 / 改值 / 标缺测时，只回读受改动分钟前后各一小时（`[t-1h, t+1h]`）的原始记录（多分钟改动取窗口并集），据此刷新受影响的入样点，再重算摘要。
- **原子生效**：读数和摘要在同一事务内写入；任何步骤失败整体回滚，接口返回 500，库中保留改前的读数和摘要。
- **旧场次摘要修正**：旧版本写入的摘要带 `summary_fixed=0` 标记。首次查询时只用该场已有的入样明细（`sample_points`）重算系数，不读取原始读数；修正结果以“仅当仍未修正”为条件落库，若同场补改先提交则以新摘要为准，迟到的重算结果不会覆盖。修正失败时查询返回 500，原读数与摘要保持不变，下次查询自动重试。修正后只读落库摘要，重启后仍有效。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/trials` | 建档 `{"trial_id": "run-1", "max_lag": 3}`，重复建档返回 409 |
| GET | `/trials/{id}` | 查看档位 |
| PUT | `/trials/{id}/readings` | 提交读数，返回最新的摘要 |
| GET | `/trials/{id}/analysis` | 读取摘要（样本数 + 各档相关系数） |

读数格式（分钟须对齐到整分，`Z` 或 `+00:00` 均可）：

```json
{
  "steam_flow": [
    {"minute": "2026-01-01T08:00:00Z", "value": 12.3},
    {"minute": "2026-01-01T08:01:00Z", "missing": true}
  ],
  "moisture": [
    {"minute": "2026-01-01T08:00:00Z", "value": 6.1}
  ]
}
```

`value` 与 `missing: true` 二选一；同一请求内同一路同一分钟不可重复。

分析返回：

```json
{
  "trial_id": "run-1",
  "max_lag": 3,
  "sample_count": 86,
  "correlations": [
    {"lag": 0, "pearson": 0.12},
    {"lag": 1, "pearson": 0.68},
    {"lag": 2, "pearson": 0.97},
    {"lag": 3, "pearson": 0.55}
  ],
  "updated_at": "2026-01-01T08:30:00+00:00"
}
```

## Docker Compose 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health
```

数据库文件保存在命名卷 `trial-data` 中（容器内 `/data/trial.db`），可用 `DB_PATH` 覆盖。

## 试跑请求

`examples/demo.py` 只用标准库：建一个 `L=3` 的场次，回填 90 分钟两路读数，再把某分钟蒸汽标缺测，最后打印分析结果。

```bash
python3 examples/demo.py                      # 默认 http://127.0.0.1:8000
python3 examples/demo.py http://host:8000
```

等价的 curl 最小流程：

```bash
curl -s -X POST localhost:8000/trials \
  -H 'Content-Type: application/json' \
  -d '{"trial_id":"curl-1","max_lag":2}'

curl -s -X PUT localhost:8000/trials/curl-1/readings \
  -H 'Content-Type: application/json' \
  -d '{
    "steam_flow": [
      {"minute":"2026-01-01T08:00:00Z","value":10.0},
      {"minute":"2026-01-01T08:01:00Z","value":11.0},
      {"minute":"2026-01-01T08:02:00Z","value":12.0},
      {"minute":"2026-01-01T08:03:00Z","value":13.0}
    ],
    "moisture": [
      {"minute":"2026-01-01T08:02:00Z","value":5.0},
      {"minute":"2026-01-01T08:03:00Z","value":6.0}
    ]
  }'

curl -s localhost:8000/trials/curl-1/analysis
```

### 复现原问题（恒定列）

蒸汽流量每分钟都是 `2.95`、含水率每分钟都是 `6.1`，三条完整样本时应返回 `null`：

```bash
curl -s -X POST localhost:8000/trials \
  -H 'Content-Type: application/json' \
  -d '{"trial_id":"steady-1","max_lag":2}'

curl -s -X PUT localhost:8000/trials/steady-1/readings \
  -H 'Content-Type: application/json' \
  -d '{
    "steam_flow": [
      {"minute":"2026-01-01T08:00:00Z","value":2.95},
      {"minute":"2026-01-01T08:01:00Z","value":2.95},
      {"minute":"2026-01-01T08:02:00Z","value":2.95},
      {"minute":"2026-01-01T08:03:00Z","value":2.95},
      {"minute":"2026-01-01T08:04:00Z","value":2.95}
    ],
    "moisture": [
      {"minute":"2026-01-01T08:02:00Z","value":6.1},
      {"minute":"2026-01-01T08:03:00Z","value":6.1},
      {"minute":"2026-01-01T08:04:00Z","value":6.1}
    ]
  }'

curl -s localhost:8000/trials/steady-1/analysis
# sample_count = 3，correlations 三档 pearson 均为 null
```

随后只把个别分钟改成 `2.951` / `2.96`、`6.1001` / `6.12`（仍然微小的可区分波动），
系数会照常计算，例如 lag 2 得到 `0.999990578082`。

旧数据卷上的场次直接查询同一路径 `/trials/{id}/analysis` 即可：首次查询会依据该场已有入样明细重算并落库，
之后再查、重启服务后都只读落库摘要。

## 本地测试（不依赖 Docker）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```
