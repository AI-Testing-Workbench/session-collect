 

# session-collection

定时扫描 testagent 会话、按正则规则匹配并把命中结果写入 session-manage 的采集服务。默认监听 `:8081`，**纯 Python 标准库实现，不连数据库，只发 HTTP**。

总体设计与跨服务约定见 [`../session2-design.md`](../session2-design.md)。本文件只描述 session-collection 自身的设计、启动与接口。管理侧（规则 CRUD、数据入库、查询、管理页）见 [`../session-manage/README.md`](../session-manage/README.md)。

---

## 1. 定位与职责

| 服务                   | 职责                                                          | 端口 | 依赖                            |
| ---------------------- | ------------------------------------------------------------- | ---- | ------------------------------- |
| `session-manage`     | 采集规则 CRUD（逻辑删除）、采集数据入库、查询接口、规则管理页 | 8091 | `pymysql`（仅此一个第三方包） |
| `session-collection` | 定时拉规则、每小时扫会话、正则匹配、写库、补采                | 8081 | 纯标准库                        |

与原服务的核心差异：

1. **判定只靠正则**。统一为「一条正则 = 一条规则」。
2. **一个 session 一行**。该会话命中的所有规则（id、名称、坐标）聚合成一行写入。
3. **规则带沙箱范围**。规则 `sandboxIds` 为空 = 全局生效；非空必须包含当前沙箱 id，过滤在采集端完成。
4. **规则热加载**。每 60 秒从 manage 拉一次，不重启生效。
5. **按天去重文件**。已扫描会话记到当天文件，跨天自动清空（次日全量重扫，靠唯一键幂等）。
6. **补采接口**。按指定时间区间重扫，忽略去重文件且不写去重文件。
7. **零第三方依赖**。`http.server` 提供 HTTP 服务，`urllib.request` 发外部请求。

上下游关系：

```text
    ┌────────────────────────────────────────────────────────┐
    │ session-collection :8081                             │
    │  rule-worker (60s)  ─▶ 内存规则快照                    │
    │  scan-worker (定时) ─▶ 列表 → 状态过滤 → 去重 → 导出     │
    │                        → 正则匹配 → 坐标 → 聚合 → 批量入库│
    │  backfill (手动)    ─▶ 指定时间区间重扫，忽略/不写去重    │
    │  data/scanned/YYYY-MM-DD.jsonl（跨天自动清理）          │
    └───────┬───────────────────────────────┬────────────────┘
            │ HTTP (urllib)                 │ HTTP (urllib)
            ▼                               ▼
   testagent core :4096              session-manage :8091
   /experimental/session             GET  /api/v1/rules
   /session /session/status          POST /api/v1/collections
   /session/{id}/export
```

## 2. 目录结构

```text
session-collection/
├── app.py              入口：HTTP 接口 + rule-worker / scan-worker 两个调度线程
├── agent.py            agent 客户端：鉴权、会话列表游标分页、状态、导出（含老版本回退）
├── process_auth.py     鉴权兜底：从本机 testagent 进程环境变量读取 Basic 凭据（仅 Windows）
├── rules.py            规则拉取、编译、沙箱过滤与热加载缓存
├── scanner.py          扫描编排、正则匹配、坐标生成、聚合、批量入库、补采
├── state.py            按天去重文件
├── config.py           环境变量 / .env 配置
├── README.md
├── data/scanned/       当日已扫描记录（运行时生成）
└── tests/test_collection.py
```

## 3. 启动与配置

### 3.1 环境变量

`TESTAGENT_CLOUD_SERVICE_ID`（沙箱 id）与 `TESTAGENT_CLOUD_SERVICE_USER`（用户 id）由运行平台注入，服务启动时**直接从当前进程环境变量读取，无需手动设置**。两者必填，任一为空立即 `SystemExit`，避免写入大量空值数据；不做进程环境探测兜底，也不设默认值。

本地未注入环境变量时启动会报错：

```text
TESTAGENT_CLOUD_SERVICE_ID 未配置
TESTAGENT_CLOUD_SERVICE_USER 未配置
```

### 3.2 启动命令

```bash
cd session-collection
python app.py
# 默认监听 0.0.0.0:8081，启动即拉一次规则；长轮询等待规则/执行令牌变化，按动态间隔定时扫描
```

启动过程：`Settings.from_env()` → 首次 `RuleCache.refresh()` → 启动 `rule-worker` / `scan-worker` 两个守护线程 → HTTP 服务。本地联调可加 `SCAN_ON_START=true` 让启动即跑一轮扫描。

### 3.3 配置项

读取优先级：进程环境变量 > 同目录 `.env` > 默认值。`.env` 支持 `#` 注释、`export ` 前缀和成对引号。

| 变量                             | 默认                            | 说明                                                                                   |
| -------------------------------- | ------------------------------- | -------------------------------------------------------------------------------------- |
| `SERVICE_HOST`                 | `0.0.0.0`                     | 监听地址                                                                               |
| `SERVICE_PORT`                 | `8081`                        | 监听端口                                                                               |
| `LOG_LEVEL`                    | `INFO`                        | 日志级别                                                                               |
| `TESTAGENT_CLOUD_SERVICE_ID`   | **必填**                  | 沙箱 id，为空启动失败                                                                  |
| `TESTAGENT_CLOUD_SERVICE_USER` | **必填**                  | 用户 id，为空启动失败                                                                  |
| `AGENT_BASE_URL`               | `http://127.0.0.1:4096`       | testagent core 地址                                                                    |
| `AGENT_USERNAME`               | `opencode`                    | Basic 认证用户名                                                                       |
| `AGENT_PASSWORD`               | 空                              | Basic 认证密码（可用`OPENCODE_SERVER_PASSWORD`）                                     |
| `AGENT_TOKEN`                  | 空                              | 已编码的 Basic 凭据（可用`AGENT_AUTH_TOKEN`）                                        |
| `AGENT_AUTH_BOOTSTRAP`         | `true`                        | 密码/令牌都空时是否尝试`/testagent/server/auth` 自举                                 |
| `AGENT_AUTH_PROCESS_LOOKUP`    | `true`                        | 自举 401/403/404 或凭据过期时，是否从本机 testagent 进程环境变量读取密码（仅 Windows） |
| `AGENT_AUTH_PATH`              | `/testagent/server/auth`      | 自举路径                                                                               |
| `AGENT_DIRECTORY`              | 空                              | 附加`x-opencode-directory` / `directory` 参数                                      |
| `AGENT_TIMEOUT_SECONDS`        | `30.0`                        | 单次请求超时                                                                           |
| `AGENT_RETRIES`                | `3`                           | agent 请求重试次数（408/425/429/5xx）                                                  |
| `MANAGE_BASE_URL`              | <br />`http://127.0.0.1:8091` | session-manage 地址                                                                    |
| `MANAGE_TIMEOUT_SECONDS`       | `10.0`                        | manage 请求超时                                                                        |
| `MANAGE_RETRIES`               | `3`                           | manage 请求重试次数（5xx 按 1s/2s/4s）                                                 |
| `RULE_POLL_SECONDS`            | `60`                          | 规则刷新兜底周期（最小 5）；manage 不支持长轮询时按此周期轮询                         |
| `RULE_POLL_WAIT_SECONDS`       | `25`                          | 规则长轮询等待秒数（0–30）；0 表示关闭长轮询，仅按 `RULE_POLL_SECONDS` 轮询 |
| `SCAN_INTERVAL_SECONDS`        | `3600`                        | 默认扫描周期（最小 60）；若规则命中动态间隔条件则以规则`scheduleIerval` 为准         |
| `SCAN_ON_START`                | `false`                       | 启动即跑一轮扫描                                                                       |
| `LOOKBACK_HOURS`               | `24`                          | 首次扫描/兜底窗口回溯小时数                                                            |
| `OVERLAP_SECONDS`              | `300`                         | 相邻扫描窗口重叠秒数                                                                   |
| `EXPORT_CONCURRENCY`           | `4`                           | 会话导出并发数                                                                         |
| `TEXT_SCAN_LIMIT`              | `100000`                      | 单字段扫描字符上限（防灾难性回溯）                                                     |
| `MAX_COORDS_PER_RULE`          | `50`                          | 单规则单会话坐标上限                                                                   |
| `STORE_BATCH_SIZE`             | `200`                         | 写库批大小                                                                             |
| `MAX_BACKFILL_HOURS`           | `168`                         | 补采最大跨度（小时）                                                                   |
| `SCAN_USER_TEXT`               | `false`                       | 是否扫描 user 消息正文                                                                 |
| `SCAN_REASONING`               | `false`                       | 是否扫描 reasoning 片段                                                                |
| `DEDUP_BY_UPDATED`             | `true`                        | 去重是否比较会话`updated`；false 则严格按 id                                         |
| `STATE_DIR`                    | `data`                        | 去重文件根目录，实际文件在`STATE_DIR/scanned/`                                       |

**agent 鉴权链路**（`agent.py` + `process_auth.py`，按优先级）：

1. 显式配置 `AGENT_PASSWORD`（与 `OPENCODE_SERVER_PASSWORD` 等价）或 `AGENT_TOKEN`，直接生成 Basic 头；
2. 否则请求 `GET /testagent/server/auth` 自举，返回 `token` 即作为凭据，`token=null` 表示服务端未设密码；
3. 自举返回 401/403/404 或业务请求返回 401（凭据过期）时，若开启 `AGENT_AUTH_PROCESS_LOOKUP`，用 `netstat` 定位监听 `AGENT_BASE_URL` 端口的 testagent 进程，读取其环境变量 `OPENCODE_SERVER_PASSWORD` / `OPENCODE_SERVER_USERNAME` 拼成 Basic 头（仅 Windows x64，凭据只存在内存中，日志不打印明文）；
4. 全部失败时抛错并提示配置 `AGENT_PASSWORD` / `AGENT_TOKEN`，不再静默按免鉴权继续。

这层进程兜底与旧版采集服务（`session-collect/session-collection`）一致：现场自举接口返回 401、但 agent 仍要求 Basic 认证时，靠它拿到真实密码。

## 4. 设计说明

### 4.1 规则加载与沙箱过滤（`rules.py`）

- `rule-worker` 每 60 秒调用 `GET /api/v1/rules?enabledOnly=true` 拉取规则；本服务只按启用状态过滤，**沙箱过滤在采集端做**。
- 每条规则用 `re.compile` 预编译；编译失败或缺少 `id/name/pattern` 的规则跳过并记 WARNING，不影响其他规则。
- 沙箱匹配：`sandboxIds` 逗号分隔，空串表示全部沙箱；非空时当前 `TESTAGENT_CLOUD_SERVICE_ID` 必须在列表中（支持多值含空格）。
- 规则同时携带 `scheduleIerval`（秒）用于 4.5 的动态定时；该值必须配合非空 `sandboxIds` 且沙箱命中才会改变扫描周期。
- 拉取失败**保留上一版快照**并计数，第 1、11、21… 次失败打 WARNING，避免 manage 抖动导致整轮不采。
- 规则为空或全部被沙箱过滤掉：本轮不采集，不是错误。
- `GET /api/v1/rules` 返回当前内存快照，便于排查「规则是否已生效」。
- 规则拉取默认使用**长轮询**：`GET /api/v1/rules?enabledOnly=true&wait=RULE_POLL_WAIT_SECONDS&version=<上次版本>`，规则增删改或下发执行令牌时 manage 立即返回；manage 不支持长轮询时自动退回 `RULE_POLL_SECONDS` 固定间隔。
- 规则对象可携带 `runRequestedTime`（立即执行令牌）。采集端只对当前沙箱适用且编译成功的规则收集待执行请求，并用 `STATE_DIR/rule-runs.json` 记录已处理令牌，重启后不会重复执行同一次请求。

- `GET /api/v1/rules` 还可带 `scans`（仅 queued）。采集端只收本沙箱的扫描任务，令牌是 `requestedTime`，已处理记录写在 `STATE_DIR/session-scans.json`。

### 4.2 正则回溯风险

标准库 `re` 没有超时机制，灾难性回溯会卡住扫描线程。三层缓解：

1. 单字段文本截断 `TEXT_SCAN_LIMIT=100000` 字符；
2. 单规则单会话用 `itertools.islice(finditer(...), MAX_COORDS_PER_RULE+1)` 惰性取，最多 50 个坐标；
3. 规则在 manage 入库时即编译校验，非法正则返回 400，不会进规则表。

### 4.3 命中坐标 JSON 规范

`match_coords` 按规则分组：

```json
[
  {
    "ruleId": "00025269a153e0eabe6258996892082d",
    "coords": [
      {
        "field": "part.text",
        "messageId": "msg_def8a1",
        "partId": "prt_3f21",
        "role": "assistant",
        "start": 128,
        "end": 151,
        "line": 4,
        "column": 12,
        "match": "Traceback (most recent call last)"
      }
    ]
  }
]
```

| 键                         | 含义                                                               |
| -------------------------- | ------------------------------------------------------------------ |
| `ruleId`                 | 外层：对应哪条规则                                                 |
| `coords`                 | 外层：该规则在本会话的全部命中                                     |
| `field`                  | 固定枚举，见下表                                                   |
| `messageId` / `partId` | 定位消息/片段；`info.title` 时为 `null`                        |
| `role`                   | `user` / `assistant`；标题级为 `null`                        |
| `start` / `end`        | 字段原始文本内的字符偏移，左闭右开（`match.start()/end()` 原值） |
| `line` / `column`      | 由字段文本换算，1 起始；`column = start - rfind("\n", 0, start)` |
| `match`                  | 命中文本快照，截断 200 字符                                        |

扫描字段白名单（顺序固定，保证坐标稳定）：

| `field`          | 取材位置                                              | 默认                     |
| ------------------ | ----------------------------------------------------- | ------------------------ |
| `info.title`     | `archive.info.title`                                | 开                       |
| `message.error`  | `message.info.error` 序列化文本                     | 开                       |
| `part.text`      | `part.text`（`type=text`，非 user、非 synthetic） | 开                       |
| `tool.output`    | `part.state.output`（`type=tool`）                | 开                       |
| `tool.error`     | `part.state.error`                                  | 开                       |
| `part.reasoning` | `part.text`（`type=reasoning`）                   | 关（`SCAN_REASONING`） |
| `user.text`      | `part.text`（`role=user`）                        | 关（`SCAN_USER_TEXT`） |

单规则单会话坐标上限 `MAX_COORDS_PER_RULE=50`，超出截断。

### 4.4 匹配与聚合算法（`scanner.py`）

需求描述是「循环 session，每个 session 匹配所有规则」；实现把**规则提到外层**，结果等价且能在某规则命中满 50 条后提前结束该规则的遍历。

```python
for rule in rules:                       # 规则外层
    coords = []
    for unit in units:                   # 会话内扫描单元
        text = unit.text[:TEXT_SCAN_LIMIT]
        for m in islice(rule.regex.finditer(text), MAX_COORDS + 1):
            coords.append(make_coord(unit, m, text))
            if len(coords) >= MAX_COORDS:
                break
    if coords:
        hits.append(RuleHit(rule.id, rule.name, coords))   # 规则名取当前最新

# 一个会话聚合为一行；未命中任何规则返回 None（不写库）
row = {
    "sessionId": info["id"],
    "sessionTitle": info.get("title") or "",
    "ruleIds": [h.rule_id for h in hits],
    "ruleNames": [h.rule_name for h in hits],
    "matchCoords": [{"ruleId": h.rule_id, "coords": h.coords} for h in hits],
    "collectedAt": collected_at,
}
```

`ruleIds` / `ruleNames` / `matchCoords` 三个数组下标一一对应；manage 侧按 `(sandboxId, sessionId)` 唯一键整体覆盖写入。

### 4.5 扫描调度与去重文件（`app.py` / `state.py`）

| 线程            | 周期                         | 行为                           |
| --------------- | ---------------------------- | ------------------------------ |
| `rule-worker` | 长轮询（默认等待 25s；兜底 `RULE_POLL_SECONDS=60s`） | `RuleCache.refresh(wait=...)` |
| `scan-worker` | 动态：默认 3600s，规则可覆盖 | `scanner.run_scheduled(...)` |

**动态定时规则**：`scan-worker` 不再固定整点触发，而是维护独立的「下一次触发时刻」`next_scan_monotonic`（首次 = 启动时刻 + 间隔，之后 = 每次扫描结束时刻 + 间隔），按 1 秒粒度轮询逼近该时刻。生效间隔由 `RuleCache.effective_interval()` 计算：

- 条件：规则 `sandboxIds` 非空（配置了沙箱 ID 集合）、`scheduleIerval > 0`、当前沙箱命中该集合。沙箱过滤已在 `compile_rule` 完成，集合为空的规则一律不参与。
- 多条规则同时满足时**取最小间隔**，保证每条规则的定时要求都被满足。
- 都不满足时用 `SCAN_INTERVAL_SECONDS`（默认 3600）。实际值有 60 秒下限，防止配置过小导致忙等。
- 规则加载（每 60 秒）改写了生效间隔时，**立即按新间隔触发一次采集**，不再等旧间隔走完；下一次触发时刻 = 该次扫描结束时刻 + 新间隔。启动时若已命中带间隔的规则，同样立即采集一次（不受 `SCAN_ON_START=false` 影响）。间隔从规则值恢复默认时只重置计时，不额外采集。
- 无论扫描成功失败都推进计时基准；`GET /health`、`/api/v1/status` 的 `scanIntervalSeconds` / `scanIntervalRuleId` / `scanIntervalRuleName` 可查看当前值与来源。

**例子**（`SCAN_INTERVAL_SECONDS=3600`，当前 `sandboxId=sb-1`）：

| 规则                  | sandboxIds       | scheduleIerval | 是否参与间隔计算 | 原因                                 |
| --------------------- | ---------------- | -------------- | ---------------- | ------------------------------------ |
| A「包含 python 字样」 | `[sb-1, sb-3]` | 60             | 是               | 非空沙箱集合包含当前 sb-1，且 60 > 0 |
| B「错误日志」         | `[sb-2]`       | 120            | 否               | 沙箱集合不含 sb-1                    |
| C「全局规则」         | `[]`           | 300            | 否               | 沙箱集合为空，按设计不参与动态间隔   |

因此本沙箱生效间隔 = `min(60)` = **60 秒**，`scanIntervalRuleId` 为规则 A。若把 A 停用或改成只含 sb-3，则没有命中规则，间隔回落到默认 **3600 秒**；若当前沙箱改为 sb-2，则只有 B 命中，间隔为 **120 秒**。若某条命中规则配置了 `scheduleIerval=10`，最终仍按 **60 秒**下限执行，不会忙等。`rule-worker` 每 60 秒重算一次；当 A 从 60 秒改成 300 秒时，下一次规则加载后立即采集一次，随后 due 按 300 秒重置。

```python
current = runtime.scan_interval
interval = max(60, current.seconds)
now = time.monotonic()
due = runtime.next_scan_monotonic
if due is None:
    runtime.next_scan_monotonic = now + interval   # 首次：建立基准
    runtime._active_interval = interval
    if current.rule_id:
        self._scheduled_scan()                     # 启动即命中规则：立即采集
elif runtime._active_interval != interval:
    runtime._active_interval = interval
    if current.rule_id:
        self._scheduled_scan()                     # 间隔变化：立即采集一次
    else:
        runtime.next_scan_monotonic = time.monotonic() + interval  # 恢复默认：只重置计时
if now >= due:
    self._scheduled_scan()                         # 内部 finally 推进 due = 结束时点 + interval
else:
    time.sleep(min(1.0, due - now))
```

> 注意：不能以 `last_scan_monotonic or now` 作为倒计时基准——首次扫描前基准为空时每轮都会重置成完整间隔，导致定时扫描**永不触发**（`SCAN_ON_START=false` 时的历史 bug）。`nextScanAt` 同样基于固定 due 展示，不会随时间整体平移。

**立即执行（requested）**：manage 下发新执行令牌后（`POST /api/v1/rules/{id}/run` 或创建规则时 `runNow=true`），`rule-worker` 在长轮询返回时发现待执行请求，`scan-worker` 立即以 `kind=requested`、`force=true` 跑一轮（窗口与定时扫描相同），并把统计回执到 `/api/v1/rules/{id}/run/ack`：成功 `done`、失败 `failed`（30 秒后重试）。单次执行成功后令牌写入 `STATE_DIR/rule-runs.json`，重启后不会重复执行；已有采集在执行时等待其结束（5 秒重试）。执行完成后下一次定时触发时刻 = 本次结束时刻 + 生效间隔。`GET /api/v1/status` 的 `pendingRunRequests` 可查看排队中的执行请求数。

**按会话导入（session）**：manage `POST /api/v1/scans` 写入 queued 任务后，同样经 `GET /api/v1/rules` 的 `scans` 下发。采集端只处理本沙箱、且 `requestedTime` 未在 `session-scans.json` 出现过的任务；`scan-worker` 以 `lastKind=session` 导出该会话，筛 assistant 消息里全部 `type=tool` 且 `state.status=completed`、无 `error` 的节点，最多 100 个 messageId 写成一行 collection（`status=active`，规则 id 为 `session-tools`）。无成功 tool 不写 collection，仍 ack `done` 且 `messages=0`。回执走 `POST /api/v1/scans/{id}/ack`。`GET /api/v1/status` 的 `pendingScanRequests` / `GET /api/v1/rules` 的 `pendingScans` 可查看排队中的会话扫描。

扫描流程：

1. **时间窗口**：下界 `max(last_end_ms - OVERLAP_SECONDS, now - LOOKBACK_HOURS)`，首次用 `now - LOOKBACK_HOURS`。
2. **会话列表**：优先 `GET /experimental/session?start=<ms>&limit=100`，按响应头 `x-next-cursor` 翻页拉全（最多 200 页），按 id 去重；404/405/501 回退 `GET /session?start=<ms>&limit=n` 单页并记 WARNING（可能漏采）。
3. **状态过滤**：`GET /session/status` 返回 `type=busy/retry` 的会话跳过，计 `skippedBusy`。
4. **去重过滤**：读当天 `data/scanned/YYYY-MM-DD.jsonl` 到内存字典；`updated` 未变（或 `DEDUP_BY_UPDATED=false` 时 id 已存在）则跳过，计 `skippedDedup`。
5. **并发导出**：`ThreadPoolExecutor(EXPORT_CONCURRENCY)` 调 `GET /session/{id}/export`；不支持时回退 `GET /session/{id}` + `GET /session/{id}/message`。现场 agent 的老版本没有 export 路由，会返回 **200 + text/html** 的 Web UI 页面，客户端把「非 JSON 响应」与 400/404/405/501 一样视为不支持并自动回退（旧版采集服务同款处理）。导出失败计入 `skippedBusy`，不写去重文件，下轮重试。
6. **匹配并聚合**：见 4.4；未命中不写库但仍占去重记录。
7. **批量写库**：每 `STORE_BATCH_SIZE=200` 行POST `/api/v1/collections`；成功批次把 `(session_id, updated)` 追加到当天去重文件并 flush；失败批次**不写**去重文件，下轮重试；已成功批次正常记录。

去重文件格式（每行一个 JSON 对象）：

```json
{"id":"ses_xxx","updated":1795573597645}
```

每次定时扫描开始会删除 `data/scanned/` 下非今日文件。每日清零意味着次日首轮全量重扫并覆盖写库，靠 manage 侧唯一键 `(sandbox_id, session_id)` 保证幂等，无脏数据。`force=true` 忽略当天去重文件强制重扫，但仍会写回去重文件；手动扫描同样会先清理过期文件。

### 4.6 补采（backfill）

```bash
curl -X POST http://127.0.0.1:8081/api/v1/backfill \
  -H 'Content-Type: application/json' \
  -d '{"startTime":"2026-11-25 00:00:00","endTime":"2026-11-25 23:59:59"}'
```

- 时间支持 `YYYY-MM-DD HH:MM:SS`、`YYYY/MM/DD HH:MM:SS`、`ISO8601`、毫秒整数（数字字符串也接受）。
- 以 `[startTime, endTime]` 作为 `time.updated` 窗口拉会话，**忽略去重文件强制重扫**，写库走同一 upsert。
- **不写去重文件**：避免把历史窗口会话误标为「今天已扫」导致定时任务跳过；重复补采是幂等的。
- 与定时扫描/手动扫描共用 `_running` 锁，冲突返回 409。
- 跨度上限 `MAX_BACKFILL_HOURS=168`，超限返回 400。

### 4.7 错误处理约定

| 场景                   | 行为                                               |
| ---------------------- | -------------------------------------------------- |
| manage 规则接口不可用  | 保留上次快照；连续失败按 1/11/21… 次打 WARNING    |
| 规则为空或全被沙箱过滤 | 本轮不采集，不是错误                               |
| 单条会话状态查询失败   | 按状态未知处理，继续扫描                           |
| 单条会话导出失败       | 计`skippedBusy` 跳过，不写去重文件，下轮重试     |
| 单批写库失败           | 该批不写去重文件；manage 5xx 按 1s/2s/4s 重试 3 次 |
| 扫描/补采并发          | 非阻塞锁，冲突返回 409`SCAN_IN_PROGRESS`         |
| 时间格式/区间非法      | 返回 400`VALIDATION_ERROR`                       |

### 4.8 采集日志与运行观测

默认 `LOG_LEVEL=INFO`，日志前缀含进程 id 与线程名（`[pid/threadName]`），用于区分多进程/多线程来源。每轮采集（定时/手动/补采）都会分配一个进程内递增的 `scanSeq`，触发日志、`采集开始`、`采集结束`、`采集异常终止` 都带同一个序号，便于把同一轮日志对齐：

```text
2026-11-30 16:10:41,868 INFO    [24460/scan-worker] __main__ | 定时扫描触发: scanSeq=#3 间隔=60 秒（规则 #...）
2026-11-30 16:10:41,869 INFO    [24460/scan-worker] scanner | 采集开始: scanSeq=#3 kind=scheduled 窗口=... force=False dryRun=False ignoreDedup=False
2026-11-30 16:10:41,869 INFO    [24460/scan-worker] scanner |   参数说明:
2026-11-30 16:10:41,869 INFO    [24460/scan-worker] scanner |   - kind=scheduled：定时扫描（按生效间隔触发）
2026-11-30 16:10:41,869 INFO    [24460/scan-worker] scanner |   - 命中条件：规则需 enabled=1、deleted=0、配置了沙箱集合且包含当前 sandboxId，且 scheduleIerval>0（秒）
2026-11-30 16:10:41,869 INFO    [24460/scan-worker] scanner |   - 间隔取值：多条命中取最小值；无命中用 SCAN_INTERVAL_SECONDS（默认 3600）；最终下限 60 秒
2026-11-30 16:10:41,869 INFO    [24460/scan-worker] scanner |   - 举例：规则A(sandboxIds=[sb-1,sb-3], 60s) 与规则B(sandboxIds=[sb-2], 120s)，当前 sb-1 → 取 60s；两条都不命中 sb-1 → 用默认 3600s
2026-11-30 16:10:41,910 INFO    [24460/scan-worker] scanner | 采集结束: scanSeq=#3 kind=scheduled {...}
```

| 阶段 | 日志关键字                                       | 含义                                                             |
| ---- | ------------------------------------------------ | ---------------------------------------------------------------- |
| 开始 | `采集开始`                                     | kind、窗口、force/dryRun/ignoreDedup 值 + 紧随其后的逐项含义说明 |
| 拉取 | `会话列表拉取完成`                             | 窗口内会话数                                                     |
| 筛选 | `运行状态与去重文件加载完成`、`会话筛选完成` | busy/retry、重复过滤结果                                         |
| 导出 | `开始导出会话`、`会话导出完成`               | 并发数、成功/失败数；单条失败另打 WARNING                        |
| 匹配 | `规则匹配开始`、`规则匹配完成`               | 参与规则数、扫描/命中会话数                                      |
| 写库 | `准备写库`、`提交写库批次`、`写库批次完成` | 行数与 inserted/updated/failed                                   |
| 结束 | `采集结束`                                     | 一行 JSON 汇总全部统计与耗时（durationMs）                       |
| 异常 | `采集异常终止`                                 | 带堆栈，锁一定释放                                               |

`采集开始` 之后紧跟的「参数说明」按行拆成独立日志记录（不再是单条多行日志），逐项解释本轮每个参数的含义与当前取值：

- `kind=scheduled`：定时扫描（按生效间隔触发）；`manual`：手动扫描（`POST /api/v1/scan`）；`backfill`：补采（`POST /api/v1/backfill`，按指定时间区间）。定时扫描额外打印「命中条件 / 间隔取值 / 触发节奏 / 举例」四行，说明当前间隔是怎么算出来的。
- `窗口`：按会话 `time.updated` 过滤，区间为 `[max(上次结束-重叠秒数, 当前-回溯小时), 当前]`（**非创建时间**）。这正是「今天 0 点后只有 1 条，但 24h 窗口里有昨天会话」的原因。
- `force=False`：已采集过的会话按去重文件跳过；`force=True`：忽略去重重新采集，但仍写回去重文件。
- `dryRun=False`：匹配后实际写库；`dryRun=True`：只做规则匹配不写库（验证规则用，目前仅补采支持）。
- `ignoreDedup=False`：按去重文件过滤，采集后写回去重文件；`ignoreDedup=True`：忽略去重且结果不写回去重（补采专用，可重复补同一批会话）。

并发冲突打 `已有采集任务在执行，跳过本次…`；自举接口不可用时打 `agent 自举接口…返回 401…尝试进程环境变量兜底`。`GET /api/v1/status` 可看 `running`、`lastScanAt`、`lastStats`、`lastError`，与日志互为补充。

## 5. 接口契约

统一约定：JSON 接口请求头 `Content-Type: application/json`；时间输出 `YYYY-MM-DD HH:MM:SS`；布尔 query 用 `true/false/1/0`。

**统一响应结构**：所有接口均返回 `{"returnCode": string, "errorMsg": string|null, "body": object|null}`。成功 `returnCode="SUC0000"` 且 `errorMsg=null`，`body` 为业务数据（下文「出参」均指 `body`）；失败 `returnCode` 为 BEE 码、`errorMsg` 为原因、`body=null`，HTTP 状态码保持现状。错误码映射：`VALIDATION_ERROR→BEE0002`、`NOT_FOUND→BEE0003`、`SCAN_IN_PROGRESS→BEE0005`、`AGENT_ERROR→BEE0006`、`INTERNAL_ERROR→BEE9999`。

### 5.1 `GET /health`

- 入参：无。
- 出参：

| 字段                    | 类型          | 含义                                                         |
| ----------------------- | ------------- | ------------------------------------------------------------ |
| `status`              | string        | 服务状态，恒为`ok`                                         |
| `sandboxId`           | string        | 当前`TESTAGENT_CLOUD_SERVICE_ID`                           |
| `userId`              | string        | 当前`TESTAGENT_CLOUD_SERVICE_USER`                         |
| `rules`               | int           | 内存规则快照中已编译且沙箱匹配的规则数                       |
| `ruleUpdatedAt`       | string / null | 上次成功拉取规则的时间；从未成功为`null`                   |
| `scanIntervalSeconds` | int           | 当前生效的扫描间隔（秒，含 60 秒下限）                       |
| `scanIntervalRuleId`  | string / null | 触发动态间隔的规则 id（32 位十六进制）；用默认值时为`null` |
| `lastScanAt`          | string / null | 上次扫描/补采开始时间                                        |
| `nextScanAt`          | string        | 按当前间隔计算的下次扫描时间                                 |
| `running`             | bool          | 当前是否有扫描或补采在执行                                   |
| `time`                | string        | 服务当前时间                                                 |

### 5.2 `POST /api/v1/scan`

手动触发一轮扫描，窗口与定时扫描相同（见 4.5）。

请求处理前会先刷新一次规则快照，因此刚在 manage 定义/修改的规则对本次手动扫描立即生效；排队中的「立即执行」请求也会在此轮一并执行并回执。`force` 未显式指定时，若存在待执行请求也会强制忽略当天去重。

- 入参：

| 字段      | 来源   | 类型 | 默认      | 含义                                                  |
| --------- | ------ | ---- | --------- | ----------------------------------------------------- |
| `force` | 请求体 | bool | `false` | `true` 忽略当天去重文件，强制重扫；仍会写回去重文件 |

> 说明：设计文档中提到的 `dryRun` 参数在本接口当前实现中未接入；如需「只匹配不写库」，请使用 `POST /api/v1/backfill` 的 `dryRun`。

- 出参：统计对象，字段含义见 5.3 表。
- 已有扫描/补采在执行时返回 409 `SCAN_IN_PROGRESS`。

```bash
curl -X POST http://127.0.0.1:8081/api/v1/scan \
  -H 'Content-Type: application/json' -d '{"force":true}'
```

### 5.3 `POST /api/v1/backfill`

按时间区间补采历史数据。

- 入参：

| 字段          | 来源   | 类型         | 必填 | 含义                                                                |
| ------------- | ------ | ------------ | ---- | ------------------------------------------------------------------- |
| `startTime` | 请求体 | string / int | 是   | 补采窗口起点；支持`YYYY-MM-DD HH:MM:SS` 等格式、ISO8601、毫秒整数 |
| `endTime`   | 请求体 | string / int | 是   | 补采窗口终点；格式同上，必须 ≥`startTime`                        |
| `dryRun`    | 请求体 | bool         | 否   | 默认`false`；`true` 只匹配不写库、不写去重文件                  |

- 约束：跨度 ≤ `MAX_BACKFILL_HOURS`，超限返回 400 `VALIDATION_ERROR`；与扫描共用锁，冲突返回 409。
- 出参（统计对象，同时也是 `/api/v1/status` 的 `lastStats` 结构）：

| 字段             | 类型   | 含义                                                            |
| ---------------- | ------ | --------------------------------------------------------------- |
| `windowStart`  | string | 规范化后的窗口起点（含）                                        |
| `windowEnd`    | string | 规范化后的窗口终点（含）                                        |
| `listed`       | int    | 列表接口按会话 id 去重后返回的会话数                            |
| `scanned`      | int    | 实际导出并参与匹配的会话数                                      |
| `skippedDedup` | int    | 因当天已扫且`updated` 未变跳过的会话数；补采恒为 0            |
| `skippedBusy`  | int    | 会话状态 busy/retry 或导出失败而跳过的会话数                    |
| `sessionsHit`  | int    | 命中至少一条规则的会话数，即写库行数（`dryRun` 下为预计行数） |
| `rulesHit`     | int    | 规则命中总次数，等于各会话命中规则数之和                        |
| `inserted`     | int    | 新增行数（`dryRun` 恒为 0）                                   |
| `updated`      | int    | 覆盖更新行数（`dryRun` 恒为 0）                               |
| `failed`       | int    | 写库失败行数                                                    |
| `durationMs`   | int    | 本次扫描/补采耗时，毫秒                                         |

示例：`{"windowStart":"2026-11-25 00:00:00","windowEnd":"2026-11-25 23:59:59","listed":120,"scanned":118,"skippedDedup":0,"skippedBusy":2,"sessionsHit":7,"rulesHit":9,"inserted":5,"updated":2,"failed":0,"durationMs":4310}`。

### 5.4 `GET /api/v1/rules`

- 入参：无。
- 出参：

| 字段          | 类型   | 含义                                     |
| ------------- | ------ | ---------------------------------------- |
| `count`     | int    | 当前内存规则数（已按沙箱过滤且编译成功） |
| `sandboxId` | string | 过滤所用沙箱 id                          |
| `rules`     | array  | 规则对象数组                             |

规则对象字段：

| 字段               | 类型   | 含义                                       |
| ------------------ | ------ | ------------------------------------------ |
| `id`             | string | 规则 id（32 位十六进制）                   |
| `name`           | string | 规则名称                                   |
| `pattern`        | string | 正则源码                                   |
| `sandboxIds`     | string | 规则声明的沙箱范围                         |
| `scheduleIerval` | int    | 规则声明的定时扫描间隔（秒），0 = 未配置   |
| `runRequestedTime` | string | manage 下发的立即执行令牌；空串表示无待执行请求 |
| `enabled`        | bool   | 恒为`true`（只加载启用规则）             |
| `compiled`       | bool   | 恒为`true`（编译失败的规则不会进入快照） |
| `compiledAt`     | string | 该快照生效时间                             |

`as_json()` 额外返回 `pendingScans`：当前沙箱排队中的会话扫描 `{id,sandboxId,sessionId,token}`。

### 5.5 `GET /api/v1/status`

- 入参：无。
- 出参：

| 字段                     | 类型          | 含义                                                         |
| ------------------------ | ------------- | ------------------------------------------------------------ |
| `running`              | bool          | 当前是否有扫描或补采在执行                                   |
| `scanIntervalSeconds`  | int           | 当前生效的扫描间隔（秒，含 60 秒下限）                       |
| `scanIntervalRuleId`   | string / null | 触发动态间隔的规则 id（32 位十六进制）；用默认值时为`null` |
| `scanIntervalRuleName` | string        | 触发动态间隔的规则名；用默认值时为空串                       |
| `lastScanAt`           | string / null | 上次扫描/补采开始时间                                        |
| `lastKind`             | string / null | `scheduled` / `manual` / `requested` / `backfill` / `session` |
| `lastStats`            | object / null | 上次统计，结构同 5.3 出参表                                  |
| `lastError`            | string / null | 上次错误摘要，无错误为`null`                               |
| `ruleUpdatedAt`        | string / null | 规则上次成功刷新时间                                         |
| `pendingRunRequests`   | int           | 排队中的「立即执行」请求数                                   |
| `pendingScanRequests`  | int           | 排队中的「按会话导入」请求数                                   |

### 5.6 错误响应

| HTTP | `returnCode` | 场景                                                  |
| ---- | -------------- | ----------------------------------------------------- |
| 400  | `BEE0002`    | 必填缺失、JSON 非法、时间格式错误、区间非法或跨度超限 |
| 404  | `BEE0003`    | 未知接口                                              |
| 409  | `BEE0005`    | 已有扫描或补采执行中                                  |
| 502  | `BEE0006`    | agent 接口故障或鉴权失败（errorMsg 给出凭据排查提示） |
| 500  | `BEE9999`    | 未预期异常                                            |

## 6. 测试

用例文件 `tests/test_collection.py`，覆盖：沙箱过滤（空串全命中/含当前 id/不含跳过/多值含空格）、一个会话命中多条规则只写一行且数组对齐、规则改名后取最新、坐标 `line/column` 与 50 条截断、同日二轮跳过与 `updated` 变化重扫、跨天文件清理、指定区间补采忽略去重文件、时间格式解析与跨度超限、规则拉取失败保留旧快照、会话列表游标翻页与 404 回退、自举 401 时进程凭据兜底、兜底关闭时报错可操作、业务 401 时刷新凭据并重试；立即执行部分覆盖待执行请求识别（仅当前沙箱适用规则）、强制扫描并回执、已处理令牌持久化后不重复执行、手动扫描前刷新规则；按会话导入覆盖本沙箱 scan 入队、他沙箱忽略、`requestedTime` 去重、成功 tool 写成一行 `status=active`、无成功 tool 不写库仍 ack `done`、超过 100 条截断、`lastKind=session`；长轮询部分覆盖 `wait`/`version` 请求参数与版本解析。

```bash
cd session-collection
python -m unittest discover -s tests -v
```

## 7. 特别说明

1. 本服务不提供管理页，规则请到 `session-manage` 的 `http://127.0.0.1:8091/` 配置。
2. 规则停用后历史采集行不删除；再次命中时按最新规则集合整体覆盖。
