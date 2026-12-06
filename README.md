# 灌溉支线漏损筛查

柳汀市园林节水小组的纯后端工作流。结合停灌末端压差、夜间基流和表龄，将稀少的核实漏损工单用于支线核查排序。向养护班下发阀区优先序及漏损预测的召回和精确率。

## 目录结构

```text
├── backend/                   构建 FastAPI 服务和后台计算进程
│   ├── migrations/            PostgreSQL 建表脚本，定义用户、数据集、计算任务和审核记录
│   ├── scripts/               装载演示账号和样本数据
│   │   └── seed_demo.py       创建演示用户并导入本项目的样本批次
│   ├── src/                   API 和后台任务共用的 Python 源码
│   │   ├── app.py             FastAPI 应用入口，挂载路由和中间件
│   │   ├── worker.py          后台进程入口，领取并执行队列中的计算任务
│   │   ├── domain/            灌溉支线漏损筛查的输入约束、算法和样本生成逻辑
│   │   │   ├── contract.py    定义观测字段、取值范围和计算参数
│   │   │   ├── algorithm.py   实现直方图梯度提升
│   │   │   └── fixture.py     生成演示用的合成观测数据
│   │   ├── models/            读写 PostgreSQL 中的用户、数据集、任务和审计记录
│   │   ├── routes/            提供登录、数据集导入、任务查询和结果审核接口
│   │   ├── schemas/           校验数据集和计算任务的请求字段
│   │   └── services/          处理数据导入、执行计算，并导出审核通过的结果
│   ├── Dockerfile             构建 API 和后台进程共用的镜像
│   └── requirements.txt       后端 Python 依赖
├── gateway/                   Nginx 入口配置，将 HTTP 请求转发至后端 API
└── docker-compose.yml         配置网关、API、后台进程、PostgreSQL 和 Redis
```

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18241/healthz
curl --fail http://127.0.0.1:18241/api/workflow
```

直接访问 API 使用端口 19241，通过网关使用 18241，PostgreSQL 映射至 17741。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `greenway-valves-w32.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-irrigation-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/valve-zones` 定位 `greenway-valves-w32.csv`。自有批次通过 `POST /api/valve-zones` 以名称和 JSON 行导入。CSV 文件通过 `POST /api/valve-zones/csv?name=<文件名>` 上传，请求类型为 `text/csv`。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。通过 `GET /api/runs/{id}/triage` 分页取得待复核项。
5. 审核员检查 直方图梯度提升 指标 `average_precision`。门槛为 ≥ 0.6，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18241/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-irrigation-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 外包队分片领取噪声精确率/召回率

分析员完成 `POST /api/runs` 并由审核员 `PUT /api/runs/{id}/review` 批准（`approve`）后，获批运行的留出支线（报告 `artifact.records`，即固定 28% 分层留出集）被按顺序切分为若干稳定支线（默认每 8 条一条，`branch-01`…）。外包队按片领取指标时，服务端把预测标记 `review` 与实况 `confirmed_loss` 交叉计数为 `tp/fp/fn/tn`，对计数加拉普拉斯噪声（计数查询敏感度 1，尺度 `1/epsilon`），再由带噪计数计算 `precision` 与 `recall`。

| 接口 | 说明 |
|---|---|
| `GET /api/metric-branches?run_id=<id>` | 支线目录：成员 ID、原始交叉计数、各支线持久隐私余额与该版本旧报 |
| `POST /api/metric-claims` | 按片领取；请求体 `run_id`、`branches`（支线 ID 数组，或 `{branch_id, observation_ids}` 显式分组；省略表示整片）、`mode`（`auto`/`fresh`/`reuse`）、`noise_scope`（`branch` 每条支线独立噪声并求和，或 `piece` 整片单次噪声）、`epsilon`（每条支线扣减的隐私额度与噪声参数，默认 1）、可选 `seed`、`piece` |
| `POST /api/metric-claims/assemble` | 只拼旧报、绝不扣额度，等价于 `mode=reuse` |
| `GET /api/metric-claims/assembly-preview?run_id=<id>&branches=branch-01&branches=branch-02` | 不落库的拼全预检 |
| `GET /api/metric-claims` / `GET /api/metric-claims/{id}` | 领取列表 / 回读原报 |
| `POST /api/metric-branches/budget` 或 `PUT /api/metric-branches/{branch_id}/budget` | 以 `{run_id, branch_id, balance}` 置额或 `{delta}` 增减（任何登录用户可调用，全程写审计） |

同一协议另有别名前缀 `/api/shard-claims`、`/api/claims`、`/api/privacy-claims` 与 `/api/shard-branches`、`/api/privacy-branches`。完整字段见 `/openapi.json` 与 `GET /api/workflow` 的 `privacy_claims`。

关键规则（与交接约定一致）：

- **同版拼全免扣**：版本键由数据集 SHA-256、调参、固定留出/阈值与隐私契约哈希得到。`auto` 先在同版成功旧报的带噪计数块中寻找恰好覆盖请求范围、成员互不重叠的精确拼合；命中则求和沿用原带噪计数（不产生新噪声、不扣额度），返回 `kind=assembled` 与 `assembled_from` 来源报告。
- **整片重估少叠噪声**：`noise_scope=piece` 对整片交叉计数只加一份拉普拉斯向量（`noise.layers=1`）；`branch` 模式按支线各加一份再求和（`layers=支线数`），拼合多份旧报则叠加对应份数噪声。无论哪种重估，片内每根支线都按 `epsilon` 扣除持久余额。
- **余额是持久账本**：额度按 `(version_key, branch_id)` 存于 PostgreSQL `privacy_ledgers`，跨班次、跨进程沿用，默认每支线 100（`PRIVACY_DEFAULT_BALANCE`）。
- **并发重叠整片停扣停算**：扣减在单个事务内对所有支线行按序 `FOR UPDATE` 并取版本级咨询锁，先校验全部余额再扣款；任一支线余额不足即返回 `402 privacy_budget_exhausted`（含 `shortages`），整片回滚、无任何部分扣减、不计算新结果。此时仍可用 `mode=reuse`/`/assemble` 领取能由旧报拼出的带噪旧数。
- **重试不重复扣额度**：`Idempotency-Key` 与运行接口同义；同一用户同键同请求体重试直接回读原领取报告，不再次扣款；同键不同请求体返回 `409 request_key_conflict`。并发同键请求由唯一约束保证只有一条报告，落败事务回滚扣款并回读胜出原报。

核心纯逻辑在 `backend/src/domain/privacy.py`（交叉计数、拉普拉斯采样、两率、范围校验、精确拼合），表结构见 `backend/migrations/003_metric_claims.sql`，单元测试见 `backend/tests/test_privacy_shards_unit.py`。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `night_flow` | 0–50 |
| `pressure_drop` | 0–90 |
| `soil_delta` | -20–60 |
| `meter_age` | 0–20 |
| `confirmed_loss` | 0–1 |

调优字段为 `iterations`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
