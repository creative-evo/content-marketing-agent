# ADR-001 长任务执行器：接口先定，实现分两步

- 状态：**部分决定**（接口已定；生产实现建议 Celery + Redis，待陈彬确认）
- 日期：2026-12-08 提出 · 2026-12-13 修订 · 提出：Claude（AI 侧）

## 背景

契约原则 2 要求解析 / 生成接口只返回 `task_id`。12/8 时代码里没有任务表和异步执行，而 12/9 要冻结 OpenAPI、12/12 联调。全栈侧此前按 Redis Stream + 独立 Worker 规划；本轮技术调研（`docs/research/02-技术框架与合规.md` §4.1）建议改用 DBOS Transact：MIT 许可的库，状态存在已有的 Postgres 里，自带持久化重试、队列限流和「等待人工审批」原语，不增加部署组件。

**2026-12-10 群内讨论带来的新情况**：

- 陈彬原本打算用 Celery，看到架构文档写了 Redis Stream 才表示「按方案为主」。
- 团队定了**不拆微服务、模块化单体、一个逻辑库**（`architecture-aliyun.md` §2.3）。AI 侧不再是独立服务，任务表并入主库。

## 决定

1. **接口固定**：`brandvault_api/tasks.py` 的 `Executor`（`submit(task_id)` / `shutdown()`）+ 任务表字段（`task_id / asset_uid / status / stages / error_code / retryable / attempts / 时间戳`，`UNIQUE(asset_uid, pipeline_version)`）。HTTP 契约不随执行器变化。
2. **I1（现在）**：SQLite 任务表 + 进程内线程池；进程重启时把未终结任务重新入队，阶段缓存保证已完成阶段不重做。
3. **上云（修订）**：**建议 Celery，Redis 作 broker**，取代自建 Redis Stream；DBOS 降为备选。**待陈彬确认。**

| | Celery + Redis | 自建 Redis Stream | DBOS |
|---|---|---|---|
| 重试 / 退避 / 限速 / 多队列 | 现成 | 全部自己写 | 现成 |
| 团队上手 | 陈彬原计划方案 | 从头搭 | 没人用过 |
| 依赖 | Redis | Redis | 必须 PostgreSQL |
| 结论 | **建议** | 不建议 | 备选 |

**为什么不再倾向 DBOS**：原先选它主要看中「等待人工审批」原语。改为「审批点结束任务、任务表记待审批、用户审批后由接口投递下一段任务」之后，这个原语不再必要；而 Celery 是全栈负责人本来就熟悉、原计划要用的方案，单体里两侧共用一套执行器更重要。

## 后果

- 单进程线程池只适合联调和小流量；多副本部署前必须换掉，同时把检索索引的「代数」从进程内存搬进数据库。
- 线程池跑 CPU 重活会和 HTTP 线程抢 GIL；接入真实 ffmpeg / 模型后，解析要移到独立进程（Celery Worker 天然满足）。
- 换 Celery 时必须配置：`visibility_timeout` 大于最长任务耗时（Redis broker 默认约 1 小时，超时会被重复投递）、`acks_late=True` + 幂等键、分钟级重试退避、超过重试上限置失败并告警。任务状态以主库任务表为准，不依赖 Celery result backend。详见 `architecture-aliyun.md` §3.2。
- 任务表从 SQLite 迁入主库 `ai` schema，字段不变。
