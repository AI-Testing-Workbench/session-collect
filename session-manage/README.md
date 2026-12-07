# session-manage

采集规则管理与采集数据入库服务。默认监听 `:8091`，**默认使用 TDSQL**（`pymysql`），本地调试可用 `--sqlite` 切成 SQLite。本服务是两套新服务中的「管理侧」：提供规则 CRUD、采集结果入库/查询和规则管理页面；「采集侧」由同目录下的 `session-collection` 承担。

总体设计与跨服务约定见 [`../session2-design.md`](../session2-design.md)。本文件只描述 session-manage 自身的设计、启动与接口。

---

## 1. 定位与职责

| 服务                   | 职责                                                          | 端口 | 依赖                            |
| ---------------------- | ------------------------------------------------------------- | ---- | ------------------------------- |
| `session-manage`     | 采集规则 CRUD（逻辑删除）、采集数据入库、查询接口、规则管理页 | 8091 | `pymysql`（仅此一个第三方包） |
| `session-collection` | 定时拉规则、每小时扫会话、正则匹配、写库、补采                | 8081 | 纯标准库                        |

与原服务的核心差异：

1. **判定只靠正则**。删除 state（IdleReason）、threshold（工具错误率）、success/abnormal 分类，统一为「一条正则 = 一条规则」。
2. **一个 session 一行**。该会话命中的所有规则（id、名称、坐标）聚合进这一行。
3. **规则带沙箱范围**。`sandbox_ids` 为空 = 全局生效；非空则必须包含当前沙箱 id。沙箱过滤在采集端做，本服务只按 `enabled=1 AND deleted=0` 返回规则。
4. **规则热加载**。采集端每 60 秒拉一次，不重启生效。
5. **规则名取最新**。重扫/补采时把当前规则名写回采集行，覆盖旧名。
6. **库表不兼容旧结构**，时间字段统一为 `created_time` / `updated_time`；旧库需按新 DDL 重建，新库从空开始。
7. **管理页面保留**，且仅本服务提供。

服务间协作：

```text
会话采集方 session-collection :8081
    ├── 每 60s  GET  /api/v1/rules?enabledOnly=true  拉规则
    └── 每批    POST /api/v1/collections             写入命中结果
                         │
                         ▼
             session-manage :8091
              ┌──────────────────────┐
              │ rule / session_collection │
              │ TDSQL(默认) / SQLite(本地) │
              └──────────────────────┘
              GET /  规则管理页（浏览器）
```

## 2. 目录结构

```text
session-manage/
├── app.py              HTTP 服务 + 全部路由（标准库 http.server）
├── db.py               数据访问 + DDL（SQLite / TDSQL 双后端）
├── config.py           命令行 / 环境变量 / .env / config.ini 解析
├── config.ini          默认配置文件（默认 TDSQL，含本地 SQLite 配置）
├── static/index.html   规则管理页（列表/新增/编辑/停用/删除）
├── requirements.txt    pymysql>=1.1（仅 TDSQL 模式需要）
├── README.md
└── tests/test_manage.py
```

依赖边界：DB 访问全部收敛在 `db.py`；若目标环境要求官方 TDSQL 驱动（如 `tdsql-python`），只需替换 `db.py` 的 `_connect()`。

## 3. 启动与配置

### 3.1 配置文件（默认 TDSQL）

默认数据库驱动是 **TDSQL**。连接信息在随服务提供的 `config.ini` 中配置：

```ini
[server]
host = 0.0.0.0
port = 8091
log_level = INFO

[database]
driver = tdsql          # 默认；本地可改成 sqlite
host =                  # TDSQL 主机
port = 3306
user =                  # TDSQL 用户名
password =              # 建议用环境变量 TDSQL_PASSWORD 注入
database =              # TDSQL 库名
charset = utf8mb4
ssl = false
pool_size = 4
sqlite_path = data/manage.db
```

`driver=tdsql` 时 `host`、`user`、`database` 必填，缺失会在启动时直接报错并提示缺少哪个字段。生产启动：

```bash
pip install -r requirements.txt
# 编辑 config.ini 填好 TDSQL 连接信息后
python app.py
```

配置文件可用 `--config <路径>` 或环境变量 `MANAGE_CONFIG=<路径>` 指定；密码等敏感信息建议用环境变量注入，不写进文件。

### 3.2 本地启动（SQLite）

本地调试不需要 TDSQL，任选一种方式切到 SQLite（优先级从高到低）：

```bash
# 方式一：命令行快捷参数（推荐，零改动）
python app.py --sqlite

# 方式二：命令行显式指定驱动和库路径
python app.py --driver sqlite --sqlite-path data/local.db

# 方式三：把 config.ini 的 [database] driver 改为 sqlite
python app.py

# 方式四：环境变量覆盖
DB_DRIVER=sqlite python app.py
```

SQLite 模式下监听 `http://0.0.0.0:8091`，数据库文件默认 `data/manage.db`，父目录自动创建、表自动初始化，无需安装 `pymysql`。

### 3.3 启动参数

| 参数                      | 含义                                            |
| ------------------------- | ----------------------------------------------- |
| `--config PATH`         | 指定 ini 配置文件路径，默认同目录`config.ini` |
| `--sqlite`              | 以 SQLite 启动，等价于`--driver sqlite`       |
| `--driver sqlite\|tdsql` | 覆盖配置中的数据库驱动                          |
| `--sqlite-path PATH`    | 覆盖 SQLite 数据库文件路径                      |
| `--host ADDR`           | 覆盖监听地址                                    |
| `--port N`              | 覆盖监听端口                                    |

`--sqlite` 与 `--driver tdsql` 冲突时会直接报错退出。

### 3.4 配置优先级与环境变量

读取优先级：**命令行参数 > 进程环境变量 > 同目录 `.env` > `config.ini` > 代码默认值**。`.env` 支持 `#` 注释、`export ` 前缀和成对引号。

| 变量               | 默认                 | 说明                                               |
| ------------------ | -------------------- | -------------------------------------------------- |
| `MANAGE_CONFIG`  | 同目录`config.ini` | 配置文件路径，可被`--config` 覆盖                |
| `SERVICE_HOST`   | `0.0.0.0`          | 监听地址                                           |
| `SERVICE_PORT`   | `8091`             | 监听端口                                           |
| `LOG_LEVEL`      | `INFO`             | 日志级别                                           |
| `DB_DRIVER`      | `tdsql`            | `sqlite` / `tdsql`；非法值告警并回退 `tdsql` |
| `SQLITE_PATH`    | `data/manage.db`   | SQLite 数据库文件路径（自动创建父目录）            |
| `TDSQL_HOST`     | 空                   | TDSQL 主机（`tdsql` 模式必填）                   |
| `TDSQL_PORT`     | `3306`             | TDSQL 端口                                         |
| `TDSQL_USER`     | 空                   | TDSQL 用户名（`tdsql` 模式必填）                 |
| `TDSQL_PASSWORD` | 空                   | TDSQL 密码                                         |
| `TDSQL_DATABASE` | 空                   | TDSQL 库名（`tdsql` 模式必填）                   |
| `TDSQL_CHARSET`  | `utf8mb4`          | 字符集                                             |
| `TDSQL_SSL`      | `false`            | 是否启用 TLS                                       |
| `DB_POOL_SIZE`   | `4`                | 连接池大小（最小 1）                               |

本服务不读取沙箱/用户环境变量：`sandboxId`、`userId` 由调用方（采集服务）在写入时传入并落库。

## 4. 数据库设计

### 4.1 `session_collection_rule` 规则表

| 字段                 | 类型          | 说明                                                                                         |
| -------------------- | ------------- | -------------------------------------------------------------------------------------------- |
| `id`               | varchar(50)   | 32 位十六进制字符串 id（如`00025269a153e0eabe6258996892082d`），由服务端生成               |
| `name`             | VARCHAR(128)  | 规则名称                                                                                     |
| `pattern`          | TEXT          | 正则表达式（Python`re` 语法）                                                              |
| `description`      | VARCHAR(512)  | 描述                                                                                         |
| `enabled`          | TINYINT       | 1 启用 / 0 停用                                                                              |
| `sandbox_ids`      | VARCHAR(1024) | 逗号分隔沙箱 id；空串 = 全部沙箱                                                             |
| `session_id`       | VARCHAR(50)   | 非空 = 按会话导入（须单个沙箱，不定时）；空串 = 正则规则                                     |
| `schedule_iterval` | INT           | 该规则的定时扫描间隔（秒），0 = 用默认每小时；仅当`sandbox_ids` 非空且当前沙箱命中时才生效 |
| `run_requested_time` | VARCHAR(32) | 最近一次「立即执行」令牌（微秒时间戳）；采集端据此触发强制扫描，返回给客户端时超过 30 分钟视为过期 |
| `last_run_time`    | VARCHAR(32)   | 最近一次执行回执时间                                                                         |
| `last_run_sandbox_id` | VARCHAR(50) | 最近一次执行回执的沙箱 id                                                                    |
| `last_run_status`  | VARCHAR(16)   | 最近一次执行状态：`done` / `failed`；空串表示尚未执行                                        |
| `last_run_stats`   | TEXT          | 最近一次执行回执 JSON：`{"runRequestedTime":"...","stats":{...},"error":"..."}`              |
| `created_time`     | DATETIME      | 创建时间                                                                                     |
| `updated_time`     | DATETIME      | 修改/删除时间（更新时刷新）                                                                  |
| `deleted`          | TINYINT       | 0 正常 / 1 已逻辑删除                                                                        |

```sql
CREATE TABLE IF NOT EXISTS `session_collection_rule` (
  `id`          varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT 'id',
  `name`        VARCHAR(128) NOT NULL,
  `pattern`     TEXT         NOT NULL,
  `description` VARCHAR(512) NOT NULL DEFAULT '',
  `enabled`     TINYINT      NOT NULL DEFAULT 1,
  `sandbox_ids` VARCHAR(1024) NOT NULL DEFAULT '',
  `session_id`  VARCHAR(50) NOT NULL DEFAULT '',
  `schedule_iterval` INT NOT NULL DEFAULT 0,
  `run_requested_time` VARCHAR(32) NOT NULL DEFAULT '',
  `last_run_time` VARCHAR(32) NOT NULL DEFAULT '',
  `last_run_sandbox_id` VARCHAR(50) NOT NULL DEFAULT '',
  `last_run_status` VARCHAR(16) NOT NULL DEFAULT '',
  `last_run_stats` TEXT NULL,
  `created_time`  DATETIME     NOT NULL,
  `updated_time`  DATETIME     NOT NULL,
  `deleted`     TINYINT      NOT NULL DEFAULT 0,
  PRIMARY KEY (`id`),
  KEY `idx_rule_active` (`deleted`, `enabled`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

SQLite 差异：`id VARCHAR(50) NOT NULL PRIMARY KEY`（`CHARACTER SET`/`COLLATE`/`COMMENT` 不适用）、`TINYINT → INTEGER`、`DATETIME → TEXT`（`YYYY-MM-DD HH:MM:SS`）、`last_run_stats` 用 `TEXT NOT NULL DEFAULT ''`、去掉 `ENGINE` / `CHARSET`。

已有 `session_collection_rule` 表的升级（TDSQL 需人工执行；SQLite 启动时自动补列）：

```sql
ALTER TABLE `session_collection_rule`
  ADD COLUMN `run_requested_time` VARCHAR(32) NOT NULL DEFAULT '',
  ADD COLUMN `last_run_time` VARCHAR(32) NOT NULL DEFAULT '',
  ADD COLUMN `last_run_sandbox_id` VARCHAR(50) NOT NULL DEFAULT '',
  ADD COLUMN `last_run_status` VARCHAR(16) NOT NULL DEFAULT '',
  ADD COLUMN `last_run_stats` TEXT NULL;
```

**所有表的主键均为服务端生成的 32 位十六进制字符串**（`uuid.uuid4().hex`），不使用自增；新项目不做旧库迁移，新库从空开始。时间字段统一为 `created_time` / `updated_time`。

### 4.2 `session_collection` 采集结果表（一个 session 一行）

| 字段              | 类型          | 说明                                                              |
| ----------------- | ------------- | ----------------------------------------------------------------- |
| `id`            | varchar(50)   | 32 位十六进制字符串主键                                           |
| `sandbox_id`    | VARCHAR(50)   | 沙箱 id                                                           |
| `user_id`       | VARCHAR(50)   | 用户 id                                                           |
| `session_id`    | VARCHAR(50)   | 会话 id                                                           |
| `session_title` | VARCHAR(512)  | 会话标题                                                          |
| `rule_ids`      | VARCHAR(2000) | 命中规则 id 的 JSON 字符串数组：`["<32位hex>","<32位hex>"]`     |
| `rule_names`    | TEXT          | 命中规则名称的 JSON 数组：`["异常堆栈","超时"]`                 |
| `match_coords`  | TEXT          | 命中坐标的 JSON 数组：`[{"ruleId":"<32位hex>","coords":[...]}]` |
| `status`        | VARCHAR(16)   | 审核状态：`pending`（默认）/ `active`（通过）/ `rejected`（删除） |
| `created_time`  | DATETIME      | 首次写入时间                                                      |
| `updated_time`  | DATETIME      | 最后一次覆盖时间（重扫/补采刷新）                                 |

唯一键：`(sandbox_id, session_id)`；索引：`updated_time`、`status`。

**对齐规则**：`rule_ids`、`rule_names`、`match_coords` 三个数组下标一一对应；`match_coords` 内再冗余 `ruleId` 便于自校验与人工排查。

```sql
CREATE TABLE IF NOT EXISTS `session_collection` (
  `id`            varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT 'id',
  `sandbox_id`    VARCHAR(50)  NOT NULL,
  `user_id`       VARCHAR(50)  NOT NULL DEFAULT '',
  `session_id`    VARCHAR(50)  NOT NULL,
  `session_title` VARCHAR(512) NOT NULL DEFAULT '',
  `rule_ids`      VARCHAR(2000) NOT NULL DEFAULT '[]',
  `rule_names`    TEXT         NOT NULL,
  `match_coords`  TEXT         NOT NULL,
  `status`        VARCHAR(16)  NOT NULL DEFAULT 'pending',
  `created_time`    DATETIME     NOT NULL,
  `updated_time`    DATETIME     NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_sandbox_session` (`sandbox_id`, `session_id`),
  KEY `idx_collection_updated` (`updated_time`),
  KEY `idx_collection_status` (`status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

已有 `session_collection` 表的升级（TDSQL 需人工执行；SQLite 启动时自动补列）：

```sql
ALTER TABLE `session_collection`
  ADD COLUMN `status` VARCHAR(16) NOT NULL DEFAULT 'pending',
  ADD KEY `idx_collection_status` (`status`);
```

写入语义（upsert，实现为按唯一键先查后 INSERT/UPDATE）：

- **整体覆盖**规则命中集合，不是增量合并：规则停用后旧命中不会残留。
- `rule_names` 每次用当前规则名写入，满足「取最新」。
- `created_time` 保持不变，只刷新 `updated_time`。
- **不覆盖 `status`**：已通过或已删除的行被重扫时仍保持 `active` / `rejected`，不会打回 `pending`。新行默认 `pending`；请求体带 `status` 时**仅 INSERT 生效**（按会话导入写 `active`）。
- 若会话在新一轮不再命中任何规则，采集端不会为它写行，本服务也**不删除历史行**。

### 4.3 坐标结构（`match_coords` 元素）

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

| 键                         | 含义                                                                                                                                     |
| -------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
| `ruleId`                 | 外层：对应哪条规则                                                                                                                       |
| `coords`                 | 外层：该规则在本会话的全部命中                                                                                                           |
| `field`                  | 扫描字段枚举：`info.title` / `message.error` / `part.text` / `tool.output` / `tool.error` / `part.reasoning` / `user.text` |
| `messageId` / `partId` | 定位消息/片段；标题级为`null`                                                                                                          |
| `role`                   | `user` / `assistant`；标题级为 `null`                                                                                              |
| `start` / `end`        | 字段原始文本内的字符偏移，左闭右开                                                                                                       |
| `line` / `column`      | 由字段文本换算，1 起始                                                                                                                   |
| `match`                  | 命中文本快照，截断 200 字符                                                                                                              |

坐标由采集服务生成，本服务只做 JSON 序列化存储与查询回显，不重新计算。

### 4.4 `like_message` 会话点赞 / 点踩表

| 字段             | 类型          | 说明                                                 |
| ---------------- | ------------- | ---------------------------------------------------- |
| `id`           | varchar(50)   | 32 位十六进制字符串主键                              |
| `sandbox_id`   | VARCHAR(50)   | 沙箱 id，默认空字符串                                |
| `user_id`      | VARCHAR(50)   | 用户 id                                              |
| `trace_id`     | VARCHAR(50)   | 追踪 id，**唯一键**（一条 trace 至多一条记录） |
| `session_id`   | VARCHAR(50)   | 会话 id                                              |
| `description`  | VARCHAR(1024) | 说明                                                 |
| `like_flag`    | TINYINT       | 1 点赞 / 2 点踩                                      |
| `created_time` | DATETIME      | 记录创建时间                                         |

```sql
CREATE TABLE IF NOT EXISTS `like_message` (
  `id`          varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT 'id',
  `sandbox_id`  VARCHAR(50) NOT NULL DEFAULT '',
  `user_id`     VARCHAR(50) NOT NULL DEFAULT '',
  `trace_id`    VARCHAR(50) NOT NULL,
  `session_id`  VARCHAR(50) NOT NULL DEFAULT '',
  `description` VARCHAR(1024) NOT NULL DEFAULT '',
  `like_flag`   TINYINT NOT NULL COMMENT '1点赞 2点踩',
  `created_time`  DATETIME NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_like_trace` (`trace_id`),
  KEY `idx_like_user` (`user_id`, `created_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

SQLite 旧库若已有 `like_message` 表但没有 `sandbox_id`，启动时 `init_schema()` 会自动补列（`VARCHAR(50) NOT NULL DEFAULT ''`），原有数据保留。此补列仅发生在 SQLite；TDSQL 不自动补列，需人工维护表结构。

**列宽约定**：单值 id 列统一为 `VARCHAR(50)`（`id`、`sandbox_id`、`user_id`、`session_id`、`trace_id`）；复数列表字段 `rule_ids` 为 `VARCHAR(2000)`，`sandbox_ids` 保持 `VARCHAR(1024)`；非 id 字段（`name`、`description`、`session_title` 等）长度保持不变。TDSQL 表结构一律人工按上述 DDL 创建与维护，程序不执行任何 `CREATE TABLE` / `ALTER TABLE`；SQLite 的 VARCHAR 长度不强制，仅按 DDL 声明。

写入语义（`POST /api/v1/message/like`）：先按 `trace_id` 查询；存在且 `like_flag` 相同则**不修改数据**（包括 `sandbox_id` 也不会被覆盖），存在但 `like_flag` 不同则只更新 `like_flag`；不存在才插入，此时写入请求中的 `sandbox_id`（默认空字符串）。三种情况的响应都是 `returnCode=SUC0000`、`body` 为 like 对象本身。取消（`DELETE /api/v1/message/like?traceId=...`）直接物理删除该行，数据已不存在，`body` 恒为 `null`。

### 4.5 `session_scan` 按会话导入任务表

管理员在规则页输入 `sandboxId` + `sessionId` 后，本表记一条 queued 任务。采集端出站拉 `GET /api/v1/rules` 时带走 `scans`，扫完再 ack。**不改** `session_collection` 的唯一键 `(sandbox_id, session_id)`：一次扫描仍只写一行 collection，N 个 messageId 放进 `matchCoords`。

| 字段               | 类型         | 说明                                      |
| ------------------ | ------------ | ----------------------------------------- |
| `id`             | varchar(50)  | 32 位十六进制字符串主键                   |
| `sandbox_id`     | VARCHAR(50)  | 目标沙箱                                  |
| `session_id`     | VARCHAR(50)  | 目标会话                                  |
| `status`         | VARCHAR(16)  | `queued` / `done` / `failed`            |
| `requested_time` | VARCHAR(32)  | 下发令牌；采集端用它去重                  |
| `acked_time`     | VARCHAR(32)  | 回执时间；未回执为空串                    |
| `collection_id`  | VARCHAR(50)  | 写入的采集行 id；无命中为空串             |
| `stats`          | TEXT         | 回执统计 JSON                             |
| `error`          | VARCHAR(1024)| 失败原因                                  |

```sql
CREATE TABLE IF NOT EXISTS `session_scan` (
  `id`             varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT 'id',
  `sandbox_id`     VARCHAR(50)  NOT NULL,
  `session_id`     VARCHAR(50)  NOT NULL,
  `status`         VARCHAR(16)  NOT NULL DEFAULT 'queued',
  `requested_time` VARCHAR(32)  NOT NULL,
  `acked_time`     VARCHAR(32)  NOT NULL DEFAULT '',
  `collection_id`  VARCHAR(50)  NOT NULL DEFAULT '',
  `stats`          TEXT         NOT NULL,
  `error`          VARCHAR(1024) NOT NULL DEFAULT '',
  PRIMARY KEY (`id`),
  KEY `idx_scan_status` (`status`, `requested_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

TDSQL 已有库需人工执行上面的 `CREATE TABLE`；SQLite 启动时自动建表。程序不对 TDSQL 做任何 `CREATE TABLE` / `ALTER TABLE`。

## 5. 规则管理页

浏览器打开 `http://127.0.0.1:8091/`，返回 `static/index.html`。功能：规则列表、新建、编辑、启用/停用、逻辑删除；列表调用 `GET /api/v1/rules?enabledOnly=false&includeDeleted=false`，表单直接调用下面的规则 CRUD 接口。非法正则会在服务端被拒绝并在页面显示错误信息。左侧另有独立的「按会话导入」：填写沙箱 ID 和会话 ID 后调用 `POST /api/v1/scans`，由对应沙箱采集服务扫描并写入测试领域。

新建规则时「保存并立即执行」会在创建后直接下发执行令牌；规则列表的「执行」按钮对启用规则调用 `POST /api/v1/rules/{id}/run`，并展示「上次执行」（时间、沙箱、成功/失败，悬停可看扫描统计）。

## 6. 接口契约

统一约定：

- JSON 接口请求头 `Content-Type: application/json`；时间输出为本地时区 `YYYY-MM-DD HH:MM:SS`，入参也接受毫秒整数。
- 布尔入参：JSON 用 `true/false`；query string 用 `true/false/1/0`。
- 入参来源标记：`路径` = URL path，`查询` = query string，`请求体` = JSON body。
- **统一响应结构**：所有 JSON 接口（不含 `GET /` 管理页）均返回 `{"returnCode": string, "errorMsg": string|null, "body": object|null}`。
  - 成功：`returnCode="SUC0000"`、`errorMsg=null`、`body` 为业务数据（无数据时为 `null`）。下文各接口的「出参」均指 `body` 内容。
  - 失败：`returnCode` 为 BEE 段错误码、`errorMsg` 为可读原因、`body=null`。HTTP 状态码保持各接口现状。
  - 错误码映射：`VALIDATION_ERROR→BEE0002`、`NOT_FOUND→BEE0003`、`INVALID_REGEX→BEE0004`、`SCAN_IN_PROGRESS→BEE0005`、`AGENT_ERROR→BEE0006`、`WRITE_FAILED/INTERNAL_ERROR→BEE9999`；未知码归 `BEE9999`。
  - 点赞点踩「同 flag 幂等」也是成功：`returnCode=SUC0000`、`body` 仍为 like 对象；状态只由 `returnCode` 表达，`body` 内不再放 `changed`/`message`/`exists`/`deleted` 等判断字段。

### 6.1 `GET /health`

- 入参：无。
- 出参：

| 字段            | 类型   | 含义                                   |
| --------------- | ------ | -------------------------------------- |
| `status`      | string | `ok` / `error`（数据库连通性决定） |
| `db.driver`   | string | `sqlite` / `tdsql`                 |
| `db.ok`       | bool   | 数据库是否可连通                       |
| `rules`       | int    | 未逻辑删除的规则数                     |
| `collections` | int    | 采集结果表总行数                       |
| `time`        | string | 服务当前时间                           |

示例：`{"status":"ok","db":{"driver":"sqlite","ok":true},"rules":12,"collections":340,"time":"2026-11-26 14:40:00"}`。

### 6.2 `GET /api/v1/rules`

- 入参：

| 字段               | 来源 | 类型 | 默认      | 含义                                    |
| ------------------ | ---- | ---- | --------- | --------------------------------------- |
| `enabledOnly`    | 查询 | bool | `false` | `true` 只返回 `enabled=1` 的规则    |
| `includeDeleted` | 查询 | bool | `false` | `true` 返回已逻辑删除的规则；默认排除 |
| `wait`           | 查询 | int  | `0`     | 长轮询等待秒数（0–30）；仅与 `version` 同时提供时生效 |
| `version`        | 查询 | string | 空串  | 上次拿到的规则版本；`wait>0` 时规则或执行令牌变化立即返回 |

- 出参：`{"total": int, "version": string, "rules": [规则对象], "scans": [扫描任务]}`。`total` 为过滤后的规则数；`version` 为当前规则集版本（`n|u|r|scan_n|scan_r`：规则数、最大 `updated_time`、最大 `run_requested_time`、queued 扫描数、queued 扫描最大 `requested_time`），采集端原样回传用于长轮询。`scans` **只含 queued**，字段：`id` / `sandboxId` / `sessionId` / `requestedTime`。

规则对象字段：

| 字段               | 类型   | 含义                                                                          |
| ------------------ | ------ | ----------------------------------------------------------------------------- |
| `id`             | string | 32 位十六进制规则 id                                                          |
| `name`           | string | 规则名称                                                                      |
| `pattern`        | string | Python`re` 正则源码                                                         |
| `description`    | string | 描述                                                                          |
| `enabled`        | bool   | 是否启用                                                                      |
| `sandboxIds`     | string | 逗号分隔沙箱 id；空串表示全部沙箱                                             |
| `scheduleIerval` | int    | 定时扫描间隔（秒），0 = 默认每小时；需`sandboxIds` 非空且当前沙箱命中才生效 |
| `runRequestedTime` | string | 最近的立即执行令牌；30 分钟内有效，之后返回空串                       |
| `lastRunTime`    | string | 最近一次执行回执时间；空串表示尚未执行                                        |
| `lastRunSandboxId` | string | 最近一次执行回执的沙箱 id                                                   |
| `lastRunStatus`  | string | 最近一次执行状态：`done` / `failed`                                          |
| `lastRunStats`   | object | 执行回执详情：`{"runRequestedTime","stats","error"}`                          |
| `createdTime`    | string | 创建时间                                                                      |
| `updatedTime`    | string | 最近修改时间                                                                  |
| `deleted`        | bool   | 是否已逻辑删除                                                                |

采集端拉取时使用 `?enabledOnly=true`，沙箱过滤由采集端自行完成。采集端默认带 `wait=25&version=<上次版本>` 长轮询：规则增删改或下发执行令牌时接口立即返回，最长等待 30 秒。

### 6.3 `POST /api/v1/rules`

- 入参：

| 字段               | 来源   | 类型   | 必填 | 含义                                                                                                |
| ------------------ | ------ | ------ | ---- | --------------------------------------------------------------------------------------------------- |
| `name`           | 请求体 | string | 是   | 规则名称，长度 1–128                                                                               |
| `pattern`        | 请求体 | string | 是   | 正则源码；`re.compile` 失败返回 400 `INVALID_REGEX`                                             |
| `description`    | 请求体 | string | 否   | 描述，长度 ≤512，默认空串                                                                          |
| `enabled`        | 请求体 | bool   | 否   | 默认`true`                                                                                        |
| `sandboxIds`     | 请求体 | string | 否   | 默认空串（全部沙箱），长度 ≤1024                                                                   |
| `scheduleIerval` | 请求体 | int    | 否   | 定时扫描间隔（秒），0–86400，默认 0；仅在`sandboxIds` 非空且采集端沙箱命中时才改变采集端定时频率 |
| `runNow`         | 请求体 | bool   | 否   | 默认`false`；`true` 时创建后立即下发执行令牌（规则需启用），等价于随后调用 `POST /api/v1/rules/{id}/run` |

- 出参：新建的规则对象（结构同 6.2），HTTP 201。

```bash
curl -X POST http://127.0.0.1:8091/api/v1/rules \
  -H 'Content-Type: application/json' \
  -d '{"name":"Python 异常堆栈","pattern":"Traceback \\(most recent call last\\)","description":"匹配异常堆栈","enabled":true,"sandboxIds":""}'
```

### 6.4 `PUT /api/v1/rules/{id}`

- 入参：

| 字段               | 来源   | 类型   | 必填 | 含义                                       |
| ------------------ | ------ | ------ | ---- | ------------------------------------------ |
| `id`             | 路径   | int    | 是   | 要修改的规则 id                            |
| `name`           | 请求体 | string | 否   | 仅传需要改的字段                           |
| `pattern`        | 请求体 | string | 否   | 变更时同样校验正则；非法返回 400           |
| `description`    | 请求体 | string | 否   | 描述                                       |
| `enabled`        | 请求体 | bool   | 否   | 启用/停用                                  |
| `sandboxIds`     | 请求体 | string | 否   | 沙箱范围                                   |
| `scheduleIerval` | 请求体 | int    | 否   | 定时扫描间隔（秒），0–86400，0 = 恢复默认 |

- 出参：更新后的规则对象（结构同 6.2）。规则不存在或已删除返回 404 `NOT_FOUND`。

```bash
curl -X PUT http://127.0.0.1:8091/api/v1/rules/12 \
  -H 'Content-Type: application/json' -d '{"enabled":false}'
```

### 6.5 `DELETE /api/v1/rules/{id}`

- 入参：`id`（路径，int）— 要删除的规则 id。
- 出参：

| 字段            | 类型   | 含义                                                |
| --------------- | ------ | --------------------------------------------------- |
| `id`          | int    | 规则 id                                             |
| `deleted`     | bool   | 恒为`true`                                        |
| `updatedTime` | string | 逻辑删除时间（写入`deleted=1, updated_time=now`） |

重复删除返回 200（幂等）；规则不存在返回 404。

### 6.5.1 `POST /api/v1/rules/{id}/run` 立即执行规则

给规则写入一个新的执行令牌（微秒时间戳）。采集服务在规则长轮询中看到新令牌后，会立即刷新规则、强制扫描当前窗口（忽略当天去重），并把结果回执到 6.5.2。manage 不主动连接沙箱，触发通过采集端的规则拉取通道下发。

- 入参：`id`（路径）。无请求体。
- 出参：规则对象（结构同 6.2，`runRequestedTime` 为新令牌）。
- 规则不存在/已删除返回 404；规则已停用返回 400 `VALIDATION_ERROR`。
- 令牌 30 分钟内有效（仅影响返回给采集端的 `runRequestedTime`，库中保留最近一次）。

```bash
curl -X POST http://127.0.0.1:8091/api/v1/rules/<id>/run
```

### 6.5.2 `POST /api/v1/rules/{id}/run/ack` 采集端执行回执

采集服务执行完「立即执行」后回写结果，用于页面展示「上次执行」。

- 入参：

| 字段                 | 来源   | 类型   | 必填 | 含义                                             |
| -------------------- | ------ | ------ | ---- | ------------------------------------------------ |
| `sandboxId`        | 请求体 | string | 否   | 执行回执的沙箱 id，长度 ≤50                      |
| `runRequestedTime` | 请求体 | string | 否   | 对应的执行令牌，原样记录                         |
| `status`           | 请求体 | string | 否   | `done`（默认）/ `failed`                     |
| `stats`            | 请求体 | object | 否   | 扫描统计对象，字段见 session-collection 5.3      |
| `error`            | 请求体 | string | 否   | 失败原因                                         |

- 出参：更新后的规则对象（`lastRunTime` / `lastRunSandboxId` / `lastRunStatus` / `lastRunStats`）。
- 规则不存在返回 404；`status` 非法返回 400。

```bash
curl -X POST http://127.0.0.1:8091/api/v1/rules/<id>/run/ack \
  -H 'Content-Type: application/json' \
  -d '{"sandboxId":"sb-1","runRequestedTime":"2026-12-06 16:00:00.123456","status":"done","stats":{"scanned":10,"sessionsHit":2}}'
```

### 6.5.3 `POST /api/v1/scans` 按会话导入

- 入参：

| 字段          | 来源   | 类型   | 必填 | 含义                         |
| ------------- | ------ | ------ | ---- | ---------------------------- |
| `sandboxId` | 请求体 | string | 是   | 目标沙箱，长度 1–50          |
| `sessionId` | 请求体 | string | 是   | 目标会话，长度 1–50          |

- 出参：扫描任务对象，HTTP 201。`status` 固定为 `queued`。本服务**不直连沙箱**，只写入 `session_scan` 并 `notify_rules`，由对应沙箱的采集端出站拉取。

| 字段              | 类型   | 含义                         |
| ----------------- | ------ | ---------------------------- |
| `id`            | string | 扫描任务 id                  |
| `sandboxId`     | string | 目标沙箱                     |
| `sessionId`     | string | 目标会话                     |
| `status`        | string | `queued` / `done` / `failed` |
| `requestedTime` | string | 下发令牌                     |
| `ackedTime`     | string | 回执时间；未回执为空串       |
| `collectionId`  | string | 写入的采集行 id              |
| `stats`         | object | 回执统计                     |
| `error`         | string | 失败原因                     |

```bash
curl -X POST http://127.0.0.1:8091/api/v1/scans \
  -H 'Content-Type: application/json' \
  -d '{"sandboxId":"sb-1","sessionId":"ses_xxx"}'
```

### 6.5.4 `POST /api/v1/scans/{id}/ack` 采集端扫描回执

- 入参：

| 字段             | 来源   | 类型   | 必填 | 含义                            |
| ---------------- | ------ | ------ | ---- | ------------------------------- |
| `id`           | 路径   | string | 是   | 扫描任务 id                     |
| `status`       | 请求体 | string | 否   | `done` / `failed`，默认 `done` |
| `sandboxId`    | 请求体 | string | 否   | 回执沙箱 id                     |
| `stats`        | 请求体 | object | 否   | 扫描统计                        |
| `collectionId` | 请求体 | string | 否   | 写入的采集行 id                 |
| `error`        | 请求体 | string | 否   | 失败原因                        |

- 出参：更新后的扫描任务对象。任务不存在返回 404。回执后该任务不再出现在 `GET /api/v1/rules` 的 `scans`。

### 6.5.5 `GET /api/v1/scans/{id}` 查询扫描任务

- 入参：路径 `id`。
- 出参：扫描任务对象（字段同 6.5.3）。任务不存在返回 404。
- 用途：导入后轮询进度。`queued` 表示还在等对应沙箱采集端拉取；`done`/`failed` 后看 `stats` / `collectionId` / `error`。

```bash
curl http://127.0.0.1:8091/api/v1/scans/<id>
```

### 6.5.6 `GET /api/v1/scans` 最近扫描任务

- 入参：

| 字段    | 来源 | 类型 | 默认 | 含义                          |
| ------- | ---- | ---- | ---- | ----------------------------- |
| `limit` | 查询 | int  | 20   | 返回条数，范围 1–100          |

- 出参：`{"total": int, "scans": [扫描任务对象]}`。按 `requested_time DESC` 返回，含 queued/done/failed。`total` 为本次返回条数。

```bash
curl http://127.0.0.1:8091/api/v1/scans?limit=20
```


### 6.6 `POST /api/v1/collections`

- 入参（顶层）：

| 字段            | 来源   | 类型   | 必填 | 含义                                                             |
| --------------- | ------ | ------ | ---- | ---------------------------------------------------------------- |
| `sandboxId`   | 请求体 | string | 是   | 沙箱 id，由采集服务从`TESTAGENT_CLOUD_SERVICE_ID` 读取后传入   |
| `userId`      | 请求体 | string | 是   | 用户 id，由采集服务从`TESTAGENT_CLOUD_SERVICE_USER` 读取后传入 |
| `collections` | 请求体 | array  | 是   | 待写入行数组，非空；每个元素代表一个会话                         |

`collections[]` 元素字段：

| 字段             | 类型         | 必填 | 含义                                                   |
| ---------------- | ------------ | ---- | ------------------------------------------------------ |
| `sessionId`    | string       | 是   | 会话 id，与`sandboxId` 构成唯一键                    |
| `sessionTitle` | string       | 否   | 会话标题                                               |
| `ruleIds`      | int[]        | 是   | 命中规则 id；与`ruleNames`、`matchCoords` 下标对应 |
| `ruleNames`    | string[]     | 是   | 命中规则名称；长度必须与`ruleIds` 一致               |
| `matchCoords`  | array        | 是   | 命中坐标数组，结构见 4.3                               |
| `status`       | string       | 否   | `pending` / `active` / `rejected`；仅 INSERT 生效，缺省 `pending`；UPDATE 不覆盖已有审核状态 |
| `collectedAt`  | string / int | 否   | 采集时间，用于写`updated_time`；缺省为服务器当前时间 |

```json
{
  "sandboxId": "6668b92c-...",
  "userId": "u-1001",
  "collections": [
    {
      "sessionId": "ses_def7999f8ffe...",
      "sessionTitle": "冒泡排序实现",
      "ruleIds": [12, 15],
      "ruleNames": ["Python 异常堆栈", "超时"],
      "matchCoords": [
        {"ruleId": 12, "coords": [{"field": "part.text", "start": 128, "end": 151, "line": 4, "column": 12, "match": "Traceback..."}]}
      ],
      "collectedAt": 1795573597645
    }
  ]
}
```

- 出参：

| 字段         | 类型  | 含义                                                             |
| ------------ | ----- | ---------------------------------------------------------------- |
| `accepted` | int   | 本次收到的行数                                                   |
| `inserted` | int   | 新插入行数                                                       |
| `updated`  | int   | 按唯一键`(sandboxId, sessionId)` 覆盖更新行数                  |
| `failed`   | int   | 写库失败行数                                                     |
| `failures` | array | 失败明细：`[{"index":0,"sessionId":"ses_xxx","reason":"..."}]` |

示例：`{"accepted":1,"inserted":1,"updated":0,"failed":0,"failures":[]}`。注意：单个元素写库失败会被记录到 `failures`，HTTP 仍返回 200，采集方据此累加 `failed`。

### 6.7 `GET /api/v1/collections`

- 入参：

| 字段          | 来源 | 类型         | 默认   | 含义                                                                                             |
| ------------- | ---- | ------------ | ------ | ------------------------------------------------------------------------------------------------ |
| `sandboxId` | 查询 | string       | 全部   | 按沙箱 id 精确过滤                                                                               |
| `sessionId` | 查询 | string       | 全部   | 按会话 id 精确过滤                                                                               |
| `ruleId`    | 查询 | int          | 全部   | 过滤`ruleIds` JSON 数组中包含该 id 的行（SQLite 用 `json_each`，TDSQL 用 `JSON_CONTAINS`） |
| `startTime` | 查询 | string / int | 无     | `updatedTime` 下界（含）                                                                       |
| `endTime`   | 查询 | string / int | 无     | `updatedTime` 上界（含）                                                                       |
| `status`    | 查询 | string       | 全部   | 按审核状态过滤：`pending` / `active` / `rejected`；非法值 400                                  |
| `limit`     | 查询 | int          | `50` | 每页条数，最大 200                                                                               |
| `offset`    | 查询 | int          | `0`  | 偏移量                                                                                           |

- 出参：`{"total": int, "limit": int, "offset": int, "collections": [行对象]}`。行对象字段：

| 字段             | 类型     | 含义                 |
| ---------------- | -------- | -------------------- |
| `id`           | int      | 行自增主键           |
| `sandboxId`    | string   | 沙箱 id              |
| `userId`       | string   | 用户 id              |
| `sessionId`    | string   | 会话 id              |
| `sessionTitle` | string   | 会话标题             |
| `ruleIds`      | int[]    | 命中的规则 id        |
| `ruleNames`    | string[] | 命中的规则名称       |
| `matchCoords`  | array    | 命中坐标，结构见 4.3 |
| `status`       | string   | `pending` / `active` / `rejected` |
| `createdTime`  | string   | 首次写入时间         |
| `updatedTime`  | string   | 最近覆盖时间         |

```bash
curl 'http://127.0.0.1:8091/api/v1/collections?status=pending&limit=10'
```

### 6.7.1 `POST /api/v1/collections/{id}/review` 审核采集记录

把采集行标为通过或删除。评测调度器的「审核」页走这个接口，不另存副本。

- 请求体：

| 字段       | 必填 | 类型   | 说明                                  |
| ---------- | ---- | ------ | ------------------------------------- |
| `action` | 是   | string | `approve` → `status=active`；`reject` → `status=rejected` |

- 出参 `body`：更新后的采集行对象（字段同 6.7）。
- `id` 不存在返回 404；`action` 非法返回 400。

```bash
curl -X POST http://127.0.0.1:8091/api/v1/collections/<id>/review \
  -H 'Content-Type: application/json' \
  -d '{"action":"approve"}'
```

### 6.8 `POST /api/v1/message/like` 点赞 / 点踩

响应统一结构见本章开头：成功 `returnCode=SUC0000`、`body` 为下方出参；失败 `returnCode=BEE0002` 等、`errorMsg` 说明原因。

- 请求体：

| 字段            | 必填 | 类型   | 说明                       |
| --------------- | ---- | ------ | -------------------------- |
| `sandboxId`   | 否   | string | 沙箱 id，长度 ≤50，默认空 |
| `userId`      | 否   | string | 用户 id                    |
| `traceId`     | 是   | string | 唯一键，长度 ≤50          |
| `sessionId`   | 否   | string | 会话 id                    |
| `description` | 否   | string | 说明，长度 ≤1024          |
| `likeFlag`    | 是   | int    | 1 点赞 / 2 点踩            |

- 出参 `body`：直接是 like 对象（`body` 内只有下表字段，没有 `changed` / `message` / `like` 等嵌套或状态判断）。

| 字段            | 类型   | 说明                 |
| --------------- | ------ | -------------------- |
| `id`          | string | 32 位十六进制记录 id |
| `sandboxId`   | string | 沙箱 id，默认空      |
| `userId`      | string | 用户 id              |
| `traceId`     | string | 唯一键               |
| `sessionId`   | string | 会话 id              |
| `description` | string | 说明                 |
| `likeFlag`    | int    | 1 点赞 / 2 点踩      |
| `createdTime` | string | 首次写入时间         |

- 语义：`traceId` 已存在且 flag 相同 -> 不改数据；flag 不同 -> 改判；不存在 -> 插入。三者都返回 HTTP 200、`returnCode=SUC0000`，差异不体现在响应状态字段中，调用方可根据返回的 `likeFlag` 判断当前状态。

### 6.9 `DELETE /api/v1/message/like?traceId=...` 取消点赞 / 点踩

- 入参：`traceId`（查询，必填）。
- 出参：`body=null`（数据已被删除，无内容可返回）；无论记录是否存在都返回 `SUC0000`，不做状态判断。

### 6.10 `GET /api/v1/message/like?traceId=...` 查询点赞状态

- 入参：`traceId`（查询，必填）。
- 出参：`body` 为 like 对象（字段同上）；不存在时 `body=null`，仍为 `SUC0000`。

### 6.11 `GET /`

- 入参：无。
- 出参：`text/html` 规则管理页（见第 5 节）。

### 6.12 错误响应

| HTTP | `returnCode` | 场景                                      |
| ---- | -------------- | ----------------------------------------- |
| 400  | `BEE0002`    | 必填缺失、字段类型/长度错误、时间格式非法 |
| 400  | `BEE0004`    | `pattern` 无法被 `re.compile` 编译    |
| 404  | `BEE0003`    | 规则 id / 资源不存在，或未知接口          |
| 500  | `BEE9999`    | 未预期异常 / 写入失败                     |

示例：`{"returnCode":"BEE0004","errorMsg":"正则编译失败: missing ), unterminated subpattern","body":null}`。

## 7. 实现要点与错误处理

- `app.py`：`http.server.ThreadingHTTPServer` + 路由分发；请求体统一校验；异常转统一错误响应；启动时解析 `--config/--sqlite/--driver` 等参数。
- `config.py`：按 `命令行 > 环境变量 > .env > config.ini > 默认值` 装配配置；默认 `DB_DRIVER=tdsql`；ini 分段短键和完整环境变量名都支持。
- `db.py`：连接池 + SQL 适配（`%s` → SQLite 的 `?`）；TDSQL 模式下 `host/user/database` 缺失时启动即报错；SQLite 开启 WAL 与 30s busy timeout；TDSQL 用 `pymysql.DictCursor`、autocommit，`ping(reconnect=True)` 保活；连接异常时重建一次。
- **主键统一**：所有表 `id` 为服务端生成的 32 位十六进制字符串（`uuid.uuid4().hex`），`execute()` 返回受影响行数而非自增主键；新项目不做旧库迁移。时间列名统一为 `created_time` / `updated_time`。
- **跨后端类型规范化**：TDSQL 的 `DATETIME`/`DATE`/`DECIMAL` 经 pymysql 读成 `datetime`/`date`/`Decimal`，SQLite 则是字符串/整数。`db.py` 的 `normalize_row()` 在 `query_one/query_all` 统一转成 `YYYY-MM-DD HH:MM:SS` 字符串（Decimal → 字符串、bytes → UTF-8）；`app.py` 的 `_send_json()` 再用 `default=str` 兜底。因此新建规则、规则列表、collections 查询在 TDSQL 下不会再报 `Object of type datetime is not JSON serializable`。
- 正则入库即编译校验，非法正则不会进入规则表，避免采集端运行期回溯/编译失败。
- 规则删除是逻辑删除：已删除规则不会被 `GET /api/v1/rules` 默认返回，也不会被采集端加载。
- **建表策略**：仅 SQLite 在启动时执行 DDL（`CREATE TABLE IF NOT EXISTS`）自动建表，无需手工建库；TDSQL 不由程序建表，表结构（含索引）须人工按 §4 的 DDL 提前创建，程序不做任何 `CREATE TABLE` / `ALTER TABLE`，避免误改线上表结构。旧库数据不迁移，含旧时间列名的库需按新 DDL 重建。
- **采集审核状态**：`session_collection.status`（`pending` / `active` / `rejected`），新行默认 `pending`，重扫/补采不覆盖审核结果；SQLite 启动时自动补列与索引，TDSQL 需按 §4.2 的 `ALTER TABLE` 人工升级。
- **按会话导入**：`POST /api/v1/scans` 写入 `session_scan`（queued），`GET /api/v1/rules` 带上 queued `scans`，`rule_version()` 把 queued 扫描算进 `n|u|r|scan_n|scan_r`。采集端出站拉取后回执 `/scans/{id}/ack`。一次扫描仍只写一行 collection，messageId 放进 `matchCoords`；INSERT 可带 `status=active`。SQLite 自动建 `session_scan`，TDSQL 按 §4.5 人工建表。
- **立即执行触发**：manage 不主动连接沙箱（容器网络不可达，采集端是出站拉取模型）。`run_requested_time` 作为令牌随 `GET /api/v1/rules` 下发，采集端对比本地 `data/rule-runs.json` 中已处理令牌后触发一次强制扫描，再通过 `/run/ack` 回写最近执行结果。长轮询（`wait`/`version`）让触发在秒级送达；manage 用 `threading.Condition` 通知本进程写入，并每 2 秒查询一次规则版本兜底多实例场景。
- **执行回执字段**：`run_requested_time` 只写不清理（返回时超 30 分钟视为过期）；`last_run_*` 每次回执覆盖（多沙箱时以最后回执为准）。SQLite 启动自动补列，TDSQL 需按 §4.1 的 `ALTER TABLE` 人工升级。

## 8. 测试

用例文件 `tests/test_manage.py`，覆盖：规则增改停删与非法正则 400、逻辑删除后 `enabledOnly` 不返回、一个 session 命中多条规则仍只写一行、规则集合变化后整体覆盖且 `created_time` 不变、规则改名后取最新、collections 查询过滤；采集审核覆盖新行默认 `pending`、`approve`/`reject` 改状态、upsert 不覆盖已审核状态、非法 status/action 400、缺失 id 404；立即执行部分覆盖创建时 `runNow`、执行令牌生成与更换、停用规则拒绝执行、回执写入 `last_run_*` 与非法状态 400；按会话导入覆盖 `POST /api/v1/scans` 入队、`GET /api/v1/rules` 带 queued `scans`、ack 后从队列消失、INSERT 可用行级 `status=active` 且 UPDATE 不覆盖；长轮询部分覆盖规则变更时立即唤醒等待中的 `GET /api/v1/rules`；配置部分覆盖默认 TDSQL、ini 读取、环境变量/命令行覆盖优先级、`--sqlite` 快捷参数和 TDSQL 必填项缺失的早失败；序列化部分覆盖 `datetime/date/Decimal/bytes` 规范化，以及模拟 TDSQL 返回 datetime 行时 `POST /api/v1/rules` 仍能正常返回 201；定时部分覆盖 `scheduleIerval` 默认值、创建/更新、非法值 400；主键部分覆盖 32 位十六进制 id；点赞点踩部分覆盖创建、同 trace 幂等、改判、删除、查询与非法入参错误信息。

```bash
cd session-manage
python -m unittest discover -s tests -v
```

## 9. 特别说明

1. 管理页只在本服务提供；`session-collection` 只有接口。
