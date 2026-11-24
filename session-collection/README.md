# session-collection

定时扫描 testagent（opencode server）的 session，解析消息与工具调用，
按**三类采集规则**判定，任一命中即采集并入库：

| 规则类别      | 判定方式                                                            | `matchTypes`                      |
| ------------- | ------------------------------------------------------------------- | ----------------------------------- |
| `state`     | 状态规则：会话终结状态等于 core/kilo 的 IdleReason（见下）          | `session_state`                   |
| `abnormal`  | 正则规则：异常特征在 assistant 文本/工具输出/错误文本中命中         | `abnormal`                        |
| `success`   | 正则规则：成功标记在上述文本中命中                                  | `completed`                       |
| `threshold` | 数据规则：指标按固定数据规范满足条件（如`tool_error_rate>=0.05`） | `tool_error_rate`/`data_metric` |
| 无命中        | 不进入上报与入库                                                    | `[]`                              |

**"正常完成 / 异常"的判定依据是 testagent-core 与 testagent-kilo 两个项目的真实状态语义，
不是正则文本**（实现在 `app/session_state.py`）：

- `IdleReason = completed | user_abort | error`（core `session/status.ts:10`、kilo v2 types）；
- 会话正常跑完默认 `completed`（core `run-state.ts:66`，即 assistant 均有 `time.completed`、
  无 error、无 pending/running 工具）——**纯代码问答也算正常完成，不要求文本里出现
  "BUILD SUCCESS / passed"**；
- `MessageAbortedError → user_abort`（core `processor.ts:871`，AbortedError 定义在
  `message-v2.ts:45`），是独立状态，**不算异常**；其它 assistant error（APIError /
  UnknownError / AuthError / OutputLengthError / StructuredOutputError /
  ContextOverflowError，见 `message-v2.ts:455-465`）→ `error`；
- 无 error 但消息未收尾 / 工具仍在跑 → `unfinished`（还没 idle），默认不采集；
- 工具错误率口径 = `state.status=="error"` 的 tool part 数 / 全部 tool part 数
  （kilo `SessionEvaluationMetrics.ts:227-228`、`ToolErrorCounter.ts:5`）。

正则规则（`abnormal`/`success`）降为**文本证据规则**，仍可自定义命中；`threshold`
按定义好的数据规范比较指标（`app/metric_rules.py` 固定字段映射与运算符，规则只提供
"指标 + 运算符 + 阈值"）。扫描时对全量候选会话做判定，busy/retry 会话作为"未完成"
安全门跳过。

所有规则均来自 session-manager 下发的启用规则（状态 + 正则 + 数据）；拉取失败或
没有启用规则时本轮不命中任何会话。本服务不内置、不回退任何规则。
session-manager 的三条默认规则即：异常数据=`state:error`、
正常执行完成的数据=`state:completed`、工具错误率≥5%=`threshold`。

上报体固定携带**环境变量里的沙箱 ID**和**本批次所有命中的 session ID**：

```json
{
  "source": "session-collection",
  "version": "0.1.0",
  "sandboxId": "sbx-demo-001",
  "sessionIds": ["ses_demo_ok", "ses_demo_traceback"],
  "count": 2,
  "matchTypeCounts": { "completed": 1, "abnormal": 1, "tool_error_rate": 1 },
  "scanId": "20261116T100046-c134ae",
  "scanAt": 1794794446939,
  "sessions": [ { "sessionId": "...", "sandboxId": "...", "state": "completed", "toolCalls": 5, "toolErrors": 1, "toolErrorRate": 0.2, "matchTypes": ["abnormal", "tool_error_rate"], "abnormalHits": [{ "rule": "python_traceback", "...": "..." }], "metricHits": [{ "rule": "工具错误率≥5%", "metric": "tool_error_rate", "operator": ">=", "threshold": 0.05, "value": 0.2 }], "toolStats": [], "...": "..." } ]
}
```

---

## 1. 接口分析结论（步骤一）

### testagent-core（`packages/opencode/src/server/...`）

| 用途         | 接口                                                                               | 关键实现                                                                                                                                                                                              |
| ------------ | ---------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 会话列表（分页） | `GET /experimental/session?start=<ms>&cursor=<ms>&limit=<n>`              | `groups/experimental.ts` `SessionListQuery`；`session/session.ts` `listGlobal` 按 `time_updated desc` 排序，`start` 为下界、`cursor` 为上界（`time_updated < cursor`），响应头 `x-next-cursor` 给出下一页游标；不可用时回退普通 `/session` 单页（会告警可能漏扫） |
| 会话列表（普通） | `GET /session?start=<ms>&limit=<n>&directory=<dir>`                            | `groups/session.ts` `ListQuery`；只有下界 `start`、无游标，无法向前翻页；仅作分页接口不可用时的兜底                                                                                     |
| 运行状态     | `GET /session/status`                                                            | `session/status.ts`：仅返回**非 idle** 的会话（`busy` / `retry`），idle 会被删除，因此"不在表里"即"已结束"                                                                                |
| 单个会话     | `GET /session/{id}`                                                              | 返回`Session.Info`（`id` / `parentID` / `title` / `directory` / `time.created                                                                                                               |
| 消息         | `GET /session/{id}/message`                                                      | `MessageV2.WithParts[]`，含 `text` / `tool` / `retry` / `step-finish` 等 part                                                                                                               |
| 归档（首选） | `GET /session/{id}/export`                                                       | `session/archive.ts`：一次返回 `{ info, messages }`，`sanitize=true` 可脱敏                                                                                                                     |
| 鉴权         | `Authorization: Basic base64(OPENCODE_SERVER_USERNAME:OPENCODE_SERVER_PASSWORD)` | `server/auth.ts`；未设置密码时不校验                                                                                                                                                                |
| 取凭据       | `GET /testagent/server/auth` → `{username, token}`                            | `groups/testagent.ts` + `middleware/authorization.ts`；`token` 就是 `base64(user:password)`，无密码时为 `null`；**仅回环地址免凭据**，远程需服务端 `TESTAGENT_SERVER_AUTH_PUBLIC=1` |
| 实例目录     | `x-opencode-directory: <percent-encoded>` 或 `?directory=`                     | `middleware/workspace-routing.ts`，header 含 `%` 时服务端会 decode                                                                                                                                |

工具调用与错误的结构（`session/message-v2.ts`）：

* `part.type == "tool"` → `state.status ∈ {pending, running, completed, error}`，失败时有 `state.error`；
* `part.type == "retry"` → LLM 重试；`part.type == "step-finish".reason` 为结束原因；
* assistant 消息 `error` 形如 `{ "name": "APIError" | "MessageAbortedError" | ... , "data": { "message": ... } }`；
* assistant 消息 `time.completed` 存在才代表这一轮生成正常收尾。

### testagent-kilo

`packages/kilo-vscode/src/testagent/cloud/archive-api.ts` 是现成的调用方参考：它正是用
`session/{id}/export`（404 时回退 `session/{id}` + `session/{id}/message`）+ Basic 认证 +
`x-opencode-directory` 头来搬运会话，本项目客户端的实现与之保持一致（含回退逻辑）。

### 鉴权：401 与凭据来源

服务端设了 `OPENCODE_SERVER_PASSWORD` 时，除公开路径外所有接口都要求 Basic 认证，直接调
`GET /session` 就是 `401 Unauthorized`。这个密码由扩展在派生 `serve` 进程时随机生成
（`kilo-vscode/src/services/cli-backend/server-manager.ts` → `OPENCODE_SERVER_PASSWORD`），
外部进程拿不到，但服务端提供了自举接口：

| 方式                             | 取值                                                                                                | 适用                                                                            |
| -------------------------------- | --------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------- |
| `GET /testagent/server/auth`   | `{"username": "...", "token": "<base64(user:password)>" \| null}`，`null` 表示未设密码、无需鉴权 | 同机/同容器回环可直接访问；远程调用需服务端设`TESTAGENT_SERVER_AUTH_PUBLIC=1` |
| `Authorization: Basic <token>` | 自己拼用户名密码                                                                                    | 已知密码（`AGENT_PASSWORD`）或已知 token（`AGENT_AUTH_TOKEN`）              |
| `?auth_token=<token>`          | 与上面同一个 token                                                                                  | Web UI 分享链接用的形式，等价于 Basic 头                                        |

客户端默认走自举：首次请求前 `GET /testagent/server/auth` 拿 token 并缓存，后续请求带
`Authorization: Basic <token>`；遇到 `401` 会丢弃缓存重新自举一次并重试；`token=null`
时不带鉴权头。

**旧版核心兜底**（实测 2026-09-15 构建的 `testagent.exe` 就是这种情况）：二进制里没有
自举接口（请求返回 401，因为鉴权中间件在路由之前拦截），密码只存在于扩展 spawn 的
`testagent.exe serve` 进程环境变量里。此时客户端按下面顺序兜底：

1. 用 `netstat -ano` 找到监听 agent 端口的进程 PID；
2. 读该进程环境块（`NtQueryInformationProcess` + `ReadProcessMemory`，仅 Windows）；
3. 取 `OPENCODE_SERVER_PASSWORD` / `OPENCODE_SERVER_USERNAME` 拼 Basic 凭据。

旧版核心的 `/session/{id}/export` 路由不存在时返回 Web UI 的 HTML 页（200 + text/html），
客户端识别到非 JSON 后会自动回退 `GET /session/{id}` + `GET /session/{id}/message`。

以上两种情况都已在本机真实 testagent.exe 上跑通：`listed=3 / analyzed=3 / matched=1 / reported=1`，回调收到 `sandboxId` + 命中的 `sessionIds`。

> 结论：**"已完成的 session" 没有专门接口**，需要 `GET /session` 列表 + `GET /session/status`
> 过滤运行中，再拉 `{id}/export` 逐条解析。本项目按此实现，语义为：
> ①不在 busy/retry 状态；②消息流正常收尾（`time.completed` 存在且无错误）。

---

## 2. 架构与流程

```
┌────────────────┐   每小时（整点）   ┌──────────────────────────────────────────┐
│ ScanScheduler  │ ───────────────▶  │ 空闲门控：/session/status + 最近活动时间   │
│ 整点触发        │                   │ Scanner.scan()（窗口 = max(水位线, 今天0点)）│
└────────────────┘                   │  1 GET /session?start=水位线             │
                                     │  2 GET /session/status → 跳过 busy/retry │
┌────────────────┐                   │  3 GET /session/{id}/export（并发 N）     │
│ StateStore     │ ◀── 水位线/去重 ──│  4 analyze_session() → 状态+正则+数据规则 │
│ data/state.json│                   │  5 按 updated 升序分批（REPORT_BATCH_SIZE）│
└────────────────┘                   │  6 每批：POST 回调 + POST 入库，逐批推进  │
                                     └──────────────────────────────────────────┘
```

* **定时节奏**：每小时整点触发（`SCAN_ALIGN_TO_HOUR=true`）；
* **当天窗口**：`SCAN_SAME_DAY_ONLY=true`（默认）时窗口下界钳到**本地 00:00** ——
  `max(lastProcessedUpdated - SCAN_OVERLAP_SECONDS, 今天0点)`，首次为 `max(now - LOOKBACK, 今天0点)`；
  所以不会回扫昨天及更早的会话。水位线锚点是**已成功处理会话的最大 `time.updated`**
  （`lastProcessedUpdated`），不是扫描结束的墙上时间——即便某轮耗时很久，也不会跳过期间
  新增但尚未扫到的会话。首次拉取用 `/experimental/session` 的 `cursor` 翻页覆盖整个窗口，
  不受单页 `AGENT_LIST_LIMIT` 截断；窗口内会话超过 `SCAN_MAX_SESSIONS` 时先处理最早的一批。
* **分批上报**：命中会话按 `updated` 升序切成 `REPORT_BATCH_SIZE`（默认 50）条一批，
  每批独立 POST 回调与 session-manager 入库；一批成功后立即把水位线推进到该批已处理的
  最大 `updated` 并落盘，中途崩溃也不丢进度。回调与入库的成功标记**各自独立记录**
  （`reported` / `stored`）：回调成功但入库失败时，下一轮只重试入库、不重复回调。
* **空闲期门控**：触发后先判定 agent 是否空闲 —— `GET /session/status` 无 `busy/retry`，
  且最近一次会话 `time.updated` 距今超过 `SCAN_IDLE_QUIET_SECONDS`（默认 300s）。
  不满足则每 `SCAN_IDLE_RETRY_SECONDS`（默认 60s）复查，最多等
  `SCAN_IDLE_MAX_WAIT_SECONDS`（默认 1800s）；超时跳过本轮，等下个整点。
  状态接口不可用时按"活动期"处理（宁可晚扫，不在跑任务时扫）。
  `POST /api/v1/scan` 默认**强制扫描**（人工触发），传 `waitForIdle=true` 才遵守门控。
* **去重**：每个 session 记一条签名（`updated|matchTypes|命中的规则名列表`），
  回调与入库各自按签名去重（`reported` / `stored`）；只有规则命中结果变化才会重新上报，
  且任一侧失败只重试该侧。`REPORT_ONLY_NEW=false` 可关闭去重。
* **并发**：`AGENT_CONCURRENCY` 控制同时拉取的会话数；单条会话失败只计数，不中断整轮。

### 代码结构

```
app/
  config.py        环境变量 → Settings（含沙箱 ID 解析、脱敏快照）
  models.py        SessionAnalysis / ScanResult / SendResult（含 camelCase 输出）
  patterns.py      正则文本证据引擎（规则来自 manager，不内置）
  metric_rules.py  数据规则：指标表达式解析 + 按固定数据规范比较指标
  session_state.py 会话终结状态判定（core/kilo IdleReason 语义，非正则）
  analyzer.py      单个 session 的结构化分析 + 三类规则命中判定
  agent_client.py  agent HTTP 客户端（重试、export 回退、Basic/directory 头）
  state.py         去重与水位线（原子写 JSON，支持按天截断）
  timeutil.py      本地自然日边界（当天 00:00）
  scheduler.py     整点定时 + 空闲期门控（等不到就跳过本轮）
  reporter.py      上报体组装 + HTTP POST（重试、dry-run、Bearer token）
  scanner.py       扫描编排
  scheduler.py     整点对齐的定时器
  api.py           FastAPI 路由
  main.py          启动入口
dev/
  mock_agent.py    假 agent（4 个样例会话，覆盖状态/正则/数据命中 + 运行中跳过）
  mock_callback.py 假回调服务（打印并留存上报体）
tests/             98 个用例：配置 / 分析器 / 规则 / 状态 / 上报 / 扫描 / 接口 / 调度 / 管理器对接
```

---

## 3. 快速开始

```bash
# Python 3.12+
python -m pip install -e ".[dev]"

cp .env.example .env          # Windows: copy .env.example .env
# 启动时会自动加载工作目录下的 .env（不覆盖进程已有环境变量）
# 按需修改，至少设置 SANDBOX_ID / AGENT_BASE_URL / REPORT_CALLBACK_URL
```

环境变量（进程环境优先；不强制读取 `.env`，需要时自行 export 或交给容器注入）：

| 变量                                    | 默认                       | 说明                                                                                                                                                                                                                                                                                        |
| --------------------------------------- | -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `TESTAGENT_CLOUD_SERVICE_ID`          | 空（自动探测）             | **沙箱 ID**，上报/入库必带。兼容旧名`SANDBOX_ID`/`TESTAGENT_SANDBOX_ID`/`AGENT_SANDBOX_ID`/`SANDBOX_SERVICE_ID`（优先级递减），或用 `SANDBOX_ID_ENV_KEY` 指定任意 key；全部为空时启动会尝试从 agent 进程环境变量兜底读取（Windows，含 `TESTAGENT_SAP_ID` 等平台实例标识） |
| `AGENT_BASE_URL`                      | `http://127.0.0.1:4096`  | agent 地址（也接受`OPENCODE_BASE_URL`）                                                                                                                                                                                                                                                   |
| `AGENT_USERNAME` / `AGENT_PASSWORD` | `opencode` / 空          | Basic 认证（也接受`OPENCODE_SERVER_USERNAME`/`OPENCODE_SERVER_PASSWORD`）                                                                                                                                                                                                               |
| `AGENT_AUTH_TOKEN`                    | 空                         | 直接给`base64(user:password)`，等价分享链接里的 `auth_token`（也接受 `OPENCODE_SERVER_AUTH_TOKEN`）                                                                                                                                                                                   |
| `AGENT_AUTH_BOOTSTRAP`                | `true`                   | 无密码/令牌时向 agent 自举凭据                                                                                                                                                                                                                                                              |
| `AGENT_AUTH_PATH`                     | `/testagent/server/auth` | 自举接口路径                                                                                                                                                                                                                                                                                |
| `AGENT_AUTH_PROCESS_LOOKUP`           | `true`                   | 兜底（仅 Windows）：自举 404/401/403 时读本机 testagent 进程环境变量里的`OPENCODE_SERVER_PASSWORD`                                                                                                                                                                                        |
| `AGENT_DIRECTORY`                     | 空                         | 会话所在目录，留空用 agent 的 cwd                                                                                                                                                                                                                                                           |
| `AGENT_LIST_LIMIT`                    | `200`                    | 单次列表拉取上限                                                                                                                                                                                                                                                                            |
| `AGENT_CONCURRENCY`                   | `4`                      | 并发拉取会话数                                                                                                                                                                                                                                                                              |
| `SCAN_INTERVAL_SECONDS`               | `3600`                   | 扫描间隔                                                                                                                                                                                                                                                                                    |
| `SCAN_ALIGN_TO_HOUR`                  | `true`                   | 对齐整点（每小时第 0 分钟）                                                                                                                                                                                                                                                                 |
| `SCAN_ON_START`                       | `true`                   | 启动即扫一轮（同样受空闲门控约束）                                                                                                                                                                                                                                                          |
| `SCAN_SAME_DAY_ONLY`                  | `true`                   | 只扫当天（本地 00:00 起）的会话                                                                                                                                                                                                                                                             |
| `SCAN_IDLE_REQUIRED`                  | `true`                   | 只在空闲期扫描                                                                                                                                                                                                                                                                              |
| `SCAN_IDLE_QUIET_SECONDS`             | `300`                    | 最近多少秒无会话更新才算空闲                                                                                                                                                                                                                                                                |
| `SCAN_IDLE_RETRY_SECONDS`             | `60`                     | 非空闲时复查间隔                                                                                                                                                                                                                                                                            |
| `SCAN_IDLE_MAX_WAIT_SECONDS`          | `1800`                   | 单轮最多等多久，超时跳过本轮                                                                                                                                                                                                                                                                |
| `SCAN_LOOKBACK_HOURS`                 | `24`                     | 首次扫描回溯窗口                                                                                                                                                                                                                                                                            |
| `SCAN_OVERLAP_SECONDS`                | `120`                    | 窗口重叠，防边界漏扫                                                                                                                                                                                                                                                                        |
| `SCAN_MAX_SESSIONS`                   | `500`                    | 单轮最多扫描会话数                                                                                                                                                                                                                                                                          |
| `TOOL_ERROR_RATE_THRESHOLD`           | `0.05`                   | 已废弃，不再参与命中判定                                                                                                                                                                                                                                                                    |
| `MIN_TOOL_CALLS`                      | `1`                      | 参与错误率计算的最小调用次数                                                                                                                                                                                                                                                                |
| `REPORT_CALLBACK_URL`                 | 空                         | 回调地址；留空则只组装不发送                                                                                                                                                                                                                                                                |
| `REPORT_CALLBACK_TOKEN`               | 空                         | 以`Authorization: Bearer <token>` 发送                                                                                                                                                                                                                                                    |
| `REPORT_CALLBACK_RETRIES`             | `3`                      | 回调重试次数（5xx/429/网络错误重试，4xx 不重试）                                                                                                                                                                                                                                            |
| `REPORT_ONLY_NEW`                     | `true`                   | 只上报新增/变化的会话（回调与入库各自独立去重）                                                                                                                                                                                                                                          |
| `REPORT_DRY_RUN`                      | `false`                  | 全局 dry-run                                                                                                                                                                                                                                                                                |
| `REPORT_BATCH_SIZE`                   | `50`                     | 每批上报/入库的会话数，逐批推进水位线                                                                                                                                                                                                                                                     |
| `STATE_FILE`                          | `data/state.json`        | 去重与水位线文件                                                                                                                                                                                                                                                                            |
| `SERVICE_HOST` / `SERVICE_PORT`     | `0.0.0.0` / `8080`     | 服务监听地址                                                                                                                                                                                                                                                                                |

启动服务：

```bash
python -m app.main          # 或：uvicorn app.main:app --host 0.0.0.0 --port 8080
```

---

## 4. 服务接口

| 方法 | 路径                                                                 | 说明                                                                            |
| ---- | -------------------------------------------------------------------- | ------------------------------------------------------------------------------- |
| GET  | `/health`                                                          | 状态、沙箱 ID、调度信息（`?probe=1` 顺带探测 agent 连通性）                   |
| GET  | `/api/v1/sessions/completed?sinceHours=24&limit=100&analyze=false` | 查询已完成会话；`analyze=true` 时返回完整判定结果，只保留 `state=completed` |
| POST | `/api/v1/scan`                                                     | 立即扫一轮。Body：`{"sinceHours":1,"dryRun":false,"includeSessions":true}`    |
| GET  | `/api/v1/scans?limit=10`                                           | 最近扫描记录（进程内保留 20 条）                                                |
| GET  | `/api/v1/scans/latest`                                             | 最近一次扫描的完整结果                                                          |
| GET  | `/api/v1/state`                                                    | 去重状态概览（上报数、水位线）                                                  |
| GET  | `/api/v1/config`                                                   | 生效配置（密码/令牌只显示是否设置）                                             |
| GET  | `/docs`                                                            | OpenAPI 文档                                                                    |

示例：

```bash
curl "http://127.0.0.1:8080/health"
curl -X POST http://127.0.0.1:8080/api/v1/scan -H 'Content-Type: application/json' -d '{"sinceHours":1}'
```

`POST /api/v1/scan` 响应（节选）：

```json
{
  "scanId": "20261116T100046-c134ae",
  "sessionsListed": 4, "sessionsAnalyzed": 3, "sessionsSkippedBusy": 1,
  "matchedCount": 3, "reportedCount": 3,
  "matchTypeCounts": {"completed": 1, "abnormal": 2},
  "report": {"ok": true, "statusCode": 200, "attempts": 1},
  "reportedSessionIds": ["ses_demo_ok", "ses_demo_traceback", "ses_demo_tool_error"]
}
```

---

## 5. 判定细节

`state` 直接取 core/kilo 的 `IdleReason` 值：`completed`（正常完成）/
`user_abort`（`MessageAbortedError`，用户中断）/ `error`（其它 assistant 错误）/
`unfinished`（还没 idle）/ `empty`。它决定状态规则（`state`）是否命中，是采集的主判定
依据；`stateHits` 记录命中的状态规则。正则/数据规则由用户在 session-manager 配置，
采集服务不内置任何规则。

下表假设默认三条规则（state:completed / state:error / tool_error_rate>=0.05）启用：

| 场景                                                  | state      | 命中规则                  | 是否采集 |
| ----------------------------------------------------- | ---------- | ------------------------- | -------- |
| 正常收尾（含纯代码问答，无成功标记文本）              | completed  | 状态规则 completed        | 是       |
| 正常收尾但文本/工具输出里有异常文本（需配置对应正则） | completed  | 状态 completed + 异常正则 | 是       |
| 5 次工具调用 1 次失败（20%）                          | completed  | 状态 completed + 数据规则 | 是       |
| 21 次调用 1 次失败（4.76%），无文本命中               | completed  | 状态 completed            | 是       |
| assistant`APIError`                                 | error      | 状态规则 error            | 是       |
| 用户中断（`MessageAbortedError`）                   | user_abort | 无（独立状态）            | 否       |
| 消息没有`time.completed`                            | unfinished | 无（还没 idle）           | 否       |
| 工具仍 running                                        | unfinished | 无                        | 否       |

正则扫描 assistant 文本、工具输出、工具错误文本、assistant/retry 错误文本；
单字段最多扫 20000 字符、每规则最多留 3 条命中摘要。数据规则按
`METRIC_FIELDS` 中登记的指标字段求值，命中详情写入 `metricHits`。
三类规则可同时命中，此时 `matchTypes` 同时包含对应的
`abnormal` / `completed` / `tool_error_rate`（或其它指标记为 `data_metric`）。

---

## 6. 本地联调（不需要真 testagent）

```bash
# 三个终端分别执行（Git Bash / Linux）
python dev/mock_agent.py --port 4096
python dev/mock_callback.py --port 9999

SANDBOX_ID=sbx-demo-001 AGENT_BASE_URL=http://127.0.0.1:4096 \
REPORT_CALLBACK_URL=http://127.0.0.1:9999/report SCAN_ON_START=false \
python -m app.main

curl -X POST http://127.0.0.1:8080/api/v1/scan -H 'Content-Type: application/json' -d '{"sinceHours":1}'
curl http://127.0.0.1:9999/received
```

**PowerShell 用户注意**：上面 `VAR=value` 前缀 + `\` 续行是 bash 语法，PowerShell
**不支持**（赋值不会生效、`\` 也不是续行符）。PowerShell 请写成每个变量一条
`$env:` 赋值，用分号或换行分隔：

```powershell
python dev/mock_agent.py --port 4096
python dev/mock_callback.py --port 9999

$env:SANDBOX_ID="sbx-demo-001"
$env:AGENT_BASE_URL="http://127.0.0.1:4096"
$env:REPORT_CALLBACK_URL="http://127.0.0.1:9999/report"
$env:SCAN_ON_START="false"
$env:SCAN_ALIGN_TO_HOUR="false"
python -m app.main

curl.exe -X POST http://127.0.0.1:8080/api/v1/scan -H "Content-Type: application/json" -d '{\"sinceHours\":1}'
curl.exe http://127.0.0.1:9999/received
```

更省事的做法：`Copy-Item .env.example .env`，把值写进 `.env` 后直接
`python -m app.main`（服务启动时会自动加载，进程环境变量优先于 `.env`）。
若 `SANDBOX_ID` / `REPORT_CALLBACK_URL` 没配上，启动日志会有明确 WARNING。

假 agent 内置 4 个会话：成功规则命中、异常规则命中（Traceback）、
工具错误文本命中异常规则、运行中（会被跳过）。
加 `--idle` 可模拟空闲期（清空运行状态、最近活动推到 1 小时前），用于验证空闲门控；
不加时因为有 busy 会话，定时扫描会被判定为"非空闲"而跳过。
加上 `--password s3cret` 可以模拟需要 Basic 鉴权的服务端（它的
`GET /testagent/server/auth` 会返回 `{"username":"opencode","token":"<base64>"}`，
其余接口不带凭据即 `401`），用来验证自举链路：

```bash
python dev/mock_agent.py --port 4096 --password s3cret
# 服务端不配 AGENT_PASSWORD，靠 /testagent/server/auth 自举
SANDBOX_ID=sbx-demo-001 AGENT_BASE_URL=http://127.0.0.1:4096 \
REPORT_CALLBACK_URL=http://127.0.0.1:9999/report python -m app.main
# 日志应出现：已从 /testagent/server/auth 获取 agent 认证凭据（username=opencode）
```

本项目已按此方式跑通一次完整链路，实测结果：

* 首轮：`listed=4 / analyzed=3 / skippedBusy=1 / matched=3 / reported=3`，回调返回 `200`，
  payload 里 `sandboxId=sbx-demo-001`、`sessionIds` 三个会话、`matchTypeCounts`
  为 `session_state=3 / completed=1 / abnormal=2`（状态规则主判定 + 正则证据）；
* 次轮：`matched=3 / reported=0`（去重生效）；
* 定时器：`SCAN_INTERVAL_SECONDS=60` 时连续两轮 `trigger=schedule` 自动执行；默认配置下
  `/health` 的 `nextRunAt` 为下一个整点。

## 7. 测试

```bash
python -m pytest -q
```

覆盖：core/kilo 语义的状态判定（纯代码问答=completed 并采集、MessageAbortedError
=user_abort 不混入 error、APIError=error、unfinished 不采集、工具错误率口径）、
正则匹配与截断、规则名签名去重与水位线、上报重试与 dry-run、扫描端到端
（MockTransport）、HTTP 接口、整点对齐调度、agent 鉴权（密码/静态 token/自举/
401 自动刷新/进程环境变量兜底/旧版 export HTML 回退）、空闲门控与当天窗口、
session-manager 对接（规则拉取/数据入库/入库失败阻塞水位线）、游标分页覆盖超单页窗口、
按批上报与逐批推进水位线、回调/入库半成功不重复回调，共 117 个用例。

## 8. 已知边界 / 后续可扩展

* 状态去重是**单实例**的本地 JSON；多副本部署需要换成 Redis/DB。
* 分页依赖 core 的 `/experimental/session`（`cursor` + `x-next-cursor`）；若部署的 core
  版本没有该路由，会回退到普通 `/session` 单页并告警，此时窗口可能未覆盖完整。
  单窗口会话数超过 `SCAN_MAX_SESSIONS`（默认 500）时本轮只处理最早的 500 条，
  其余按水位线下一轮继续。
* 子 agent 会话（`parentID` 非空）目前与主会话一起分析上报；如需只报顶层会话，
  可在 `scanner.py` 的候选过滤处加一条 `parentID is None`。
* 上报只带 session 维度指标与命中证据，不传消息正文；需要附录文本时可按 sessionId
  回查 `GET /session/{id}/export`。
* **session-manager 对接**：规则默认从 `MANAGER_BASE_URL`（默认
  `http://127.0.0.1:8090`）的 `GET /api/v1/rules?enabledOnly=true` 读取，
  `state`（状态规则，core/kilo IdleReason）、`abnormal`/`success`（正则证据）与
  `threshold`（数据规则）**三类规则同时生效**，拉取失败或三类规则都为空时本轮
  不命中任何会话，不回退内置规则。命中的会话通过
  `POST /api/v1/collections` 入库（`evaluation_collect.session_collection`，按
  sandboxId+sessionId upsert，含 `state_hits` / `metric_hits` 命中详情）。入库失败与回调失败一样
  会阻塞水位线推进，下一轮重试。本地无 TDSQL 时可用
  `python dev/mock_manager.py --port 8091` 联调。
* **threshold 数据规则**：pattern 形如 `<指标><运算符><数值>`，如
  `tool_error_rate>=0.05`、`tool_errors>2`、`retry_count>=1`。可用指标见
  `app/metric_rules.py: METRIC_FIELDS`（工具错误率/工具错误数/工具调用数/错误数/
  重试数/耗时/消息数），运算符 `>=` `>` `<=` `<` `==` `!=`。指标计算逻辑按固定
  数据规范在代码中实现，规则只配置阈值条件；命中写入 `metricHits` 并入库。
* **sandboxId 为空时不再"盲发"入库请求**：采集侧会直接给出可诊断错误（提示设置
  `TESTAGENT_CLOUD_SERVICE_ID`）并阻塞水位线，避免 session-manager 返回的 400 被
  埋在日志里；启动时若未配置，会先尝试从 agent 进程环境变量自动探测（Windows，
  含 `TESTAGENT_SAP_ID`）。
* **Windows 连接噪声过滤**：Proactor 事件循环在 keep-alive 连接被对端关闭时抛出的
  `ConnectionResetError [WinError 10054]` 属于连接销毁阶段的噪声（不影响请求），
  `app/loopguard.py` 已在启动时装过滤器忽略，其余异常仍正常打印。
