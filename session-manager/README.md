# session-manager

session 采集规则管理与采集数据存储服务。前端页面配置采集规则（添加 / **编辑** /
**启用·停用** / 删除）→ 落库 **数据库 `evaluation_collect.rule` 表**（默认 TDSQL，
本地测试可切 MySQL 8.0）；采集服务（session-collection）从本服务读取规则，并把
命中的 session 数据写入 **`evaluation_collect.session_collection` 表**。

> 停用的规则不会下发给采集服务（`GET /api/v1/rules?enabledOnly=true` 已过滤）。

## 0. 数据库后端：TDSQL（默认）/ MySQL 8.0（测试）/ SQLite（兜底）

三种后端共用同一套上层接口与表结构，连接参数**相互独立**：

| 后端              | 环境变量        | 说明                                                                                                             |
| ----------------- | --------------- | ---------------------------------------------------------------------------------------------------------------- |
| `tdsql`（默认） | `TDSQL_*`     | 生产环境                                                                                                         |
| `mysql`         | `MYSQL_*`     | 本地测试，MySQL 8.0（默认 root /`tanglong1986` / 3306 / `evaluation_collect`）                               |
| `sqlite`        | `SQLITE_PATH` | 零依赖兜底：Python 内置`sqlite3`，本地文件库（默认 `data/session_manager.db`），启动时自动创建库文件与两张表 |

切换方式（命令行参数优先于 `.env` 里的 `DB_TYPE`）：

```powershell
# 默认用 TDSQL 启动
python -m app.main

# 本地测试：改用 MySQL 8.0
python -m app.main --db-type mysql

# 没有外部数据库时：改用 SQLite（自动建库建表 + 默认规则落库）
python -m app.main --db-type sqlite

# SQLite 库文件位置也可以自定义
$env:SQLITE_PATH="D:/data/manager.db"; python -m app.main --db-type sqlite

# 组合其他参数
python -m app.main --db-type mysql --port 8091

# 或者只用环境变量
$env:DB_TYPE="mysql"; python -m app.main
```

> MySQL 8.0 默认认证插件 `caching_sha2_password` 需要 `cryptography`
> （已列入依赖，`pip install -e ".[dev]"` 会自动装上）。
> SQLite 后端零外部依赖；业务 SQL 统一按 MySQL 风格 `%s` 占位符书写，
> SQLite 侧自动翻译为 `?` 并适配 upsert（`ON CONFLICT ... DO UPDATE`）语法。

## 1. 接口一览

| 方法   | 路径                                        | 说明                                                                                                                                                               |
| ------ | ------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| GET    | `/`                                       | 前端规则配置页面（添加 /**编辑** / **启用·停用** / 删除）                                                                                             |
| GET    | `/health`                                 | 健康检查（含 TDSQL 状态；不可用时`status=degraded`）                                                                                                             |
| POST   | `/api/v1/rules`                           | **添加采集规则**（name 唯一、正则/阈值校验，重复返回 409）                                                                                                   |
| GET    | `/api/v1/rules?enabledOnly=true`          | **读取采集规则**                                                                                                                                             |
| PUT    | `/api/v1/rules/{id}`                      | **编辑采集规则**（部分更新：名称/类别/正则/级别/说明/`enabled` 启停；改类别时按生效值交叉校验 pattern，重名 409）                                          |
| DELETE | `/api/v1/rules/{id}`                      | **按 id 删除采集规则**                                                                                                                                       |
| DELETE | `/api/v1/rules?name=xxx`                  | **按 name 删除采集规则**                                                                                                                                     |
| POST   | `/api/v1/collections`                     | 采集数据写入（供 session-collection 调用，单条/批量均支持）                                                                                                        |
| GET    | `/api/v1/collections?startTime=&endTime=` | **按时间段查询采集数据**（毫秒时间戳或 `YYYY-MM-DD[ HH:MM:SS]`，另支持 `sandboxId`/`status`/`sessionId`/`limit`/`offset`；不传时间默认最近 24h） |

写入方鉴权（可选）：配置 `INGEST_TOKEN` 后，`POST /api/v1/collections` 需带
`Authorization: Bearer <token>`。

## 2. 表结构（启动时自动创建）

```sql
-- 库：evaluation_collect
rule (
  id BIGINT PK AI, name VARCHAR(128) UNIQUE, category VARCHAR(16),   -- abnormal/success/threshold
  pattern TEXT, severity VARCHAR(16), description VARCHAR(512),
  enabled TINYINT(1), created_at DATETIME, updated_at DATETIME
)
session_collection (
  id BIGINT PK AI, scan_id VARCHAR(64), sandbox_id VARCHAR(128), session_id VARCHAR(128),
  title VARCHAR(512), status VARCHAR(32), match_types VARCHAR(128),
  tool_calls INT, tool_errors INT, tool_error_rate DOUBLE,
  error_count INT, retry_count INT, session_updated_at BIGINT,
  detail JSON, collected_at DATETIME,
  UNIQUE KEY (sandbox_id, session_id),      -- 重复写入走 upsert 更新
  KEY (collected_at), KEY (status)
)
```

## 3. 启动

```powershell
cd D:\workspace\testgent\session-manager
Copy-Item .env.example .env    # 填 TDSQL_*（生产）或 MYSQL_*（本地测试）
python -m pip install -e ".[dev]"
python -m app.main             # 默认 0.0.0.0:8090，后端用 DB_TYPE（默认 tdsql）
python -m app.main --db-type mysql   # 本地测试直接指定 MySQL 8.0
```

* 默认自动建库建表（`TDSQL_AUTO_CREATE` / `MYSQL_AUTO_CREATE`，均可关）；
* **默认规则自动落库**：建表成功后，会把以下三条默认规则幂等写入 `rule` 表
  （按 `name` 查重，已存在的不会被覆盖；用户删除后重启会补回被删的那条）：| name               | category  | pattern                                                                      | 说明                                                                             |
  | ------------------ | --------- | ---------------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
  | 异常数据           | abnormal  | Traceback /`XxxError:` / 非零退出码 / 权限 / 超时 / 网络等异常特征合并正则 | 对应采集侧「异常数据」条件，正则合并自 session-collection 内置`ABNORMAL_RULES` |
  | 正常执行完成的数据 | success   | tests passed / BUILD SUCCESS / completed successfully 等成功标记合并正则     | 对应「正常执行完成」的文本证据（结构化判定在采集侧）                             |
  | 工具错误率≥5%     | threshold | `tool_error_rate>=0.05`                                                    | 采集侧解析后覆盖本地`TOOL_ERROR_RATE_THRESHOLD`                                |
* TDSQL 连不上时服务仍会启动（`/health` 显示 degraded），规则/采集接口返回 `503`
  并提示原因——不会静默丢数据。

## 4. session-collection 对接（环境变量）

| 变量                                              | 默认                      | 说明                                                                                           |
| ------------------------------------------------- | ------------------------- | ---------------------------------------------------------------------------------------------- |
| `MANAGER_ENABLED`                               | `true`                  | 关闭后规则用内置、数据不回写                                                                   |
| `MANAGER_BASE_URL`                              | `http://127.0.0.1:8090` | 本服务地址                                                                                     |
| `MANAGER_TIMEOUT_SECONDS` / `MANAGER_RETRIES` | `10` / `3`            | 超时与重试                                                                                     |
| `MANAGER_INGEST_TOKEN`                          | 空                        | 与`INGEST_TOKEN` 对应                                                                        |
| `RULES_SOURCE`                                  | `manager`               | `manager`=接口读取（失败/为空回退内置）；`builtin`=仅内置；`merged`=合并（同名内置优先） |

## 5. 测试与联调

```powershell
python -m pytest -q                       # 22 个用例（接口/种子/后端配置/SQLite 专项）
python ../session-collection/dev/mock_manager.py --port 8091   # 无数据库的联调替身

# 用真实 MySQL 8.0 做端到端验证（自动建库建表 + 三条默认规则落库）
python -m app.main --db-type mysql

# 或用 SQLite 做端到端验证（零依赖，自动创建库文件与表）
python -m app.main --db-type sqlite
```
