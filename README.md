# Otari2API

面向 [otari.ai](https://otari.ai) 的 OpenAI 兼容 API 聚合网关，仓库同时包含批量注册流水线。

**注册流水线**（`otari_*.py`）：通过无头 Chrome 获取 AWS WAF token，批量注册账号、
轮询邮箱完成验证并提取 `otk_` Key。它与网关互相独立，运行网关不需要它。

**Otari2API 网关**（`otari_gateway/`）：把多个 `otk_` Key 组成一个可观测、可调度的
Key 池，对外只暴露一个 OpenAI 兼容端点。它主要解决三件事：

- **多 Key 池化** —— 客户端只配置一个 `base_url`，网关负责选 Key、换 Key、限流和隔离故障。
- **稳定性与成本** —— 熔断、降级、冷却、重试避免坏 Key 拖垮整体；会话粘性和
  `prompt_cache_key` 提高上游 prefix cache 命中率，减少重复计费。
- **可运维** —— WebUI 看板、余额刷新、状态持久化、健康检查；重启后冷却、绑定和统计不丢。

> **免责声明** —— 仅供研究与互操作性测试。请遵守目标服务的服务条款和当地法律，
> 使用后果由你自行承担。

## 特性

**接口兼容**

- `/v1/chat/completions`，支持 SSE 流式输出
- `/v1/models`，带 TTL 缓存
- 其它 `/v1/*` 端点（completions、embeddings、audio 等）JSON / multipart 透传
- 客户端可用 OpenAI SDK、curl 或任意兼容实现

**Key 池**

- 从 JSONL 文件热加载账号，增删 Key 无需重启
- 每个 Key 的余额、健康状态、冷却截止时间、请求/错误计数持久化
- 支持 HTTP(S) 代理列表轮换，失败代理自动冷却

**调度与风控**

- 三种选路策略：`weighted`（空闲加权 + Top-N 抽签）、`round_robin`、`sequential`
- 会话粘性：同一会话固定同一上游 Key，默认 30 分钟
- `401/402/403` 指数退避熔断；连续失败进入降级窗口；`429` 软冷却
- 单 Key 并发上限、全局并发上限、单 Key 每分钟请求数
- 余额地板：余额不足的 Key 在还有更富余 Key 时自动让路
- 失败自动换 Key 重试；`400/404` 等客户端错误直接返回

**运维**

- WebUI：Key 池表格、余额、状态、并发、权重、RPM、请求趋势、实时日志、聊天测试
- 后台周期刷新余额 + 手动刷新按钮
- `/healthz` 免鉴权健康检查，Docker 镜像自带 `HEALTHCHECK`
- 运行时切换策略并持久化，重启后仍生效
- 零第三方依赖，仅需 Python 3.10+ 标准库

## 架构

```
┌──────────────┐   Bearer 鉴权    ┌────────────────────┐   otk_ key    ┌───────────────┐
│ OpenAI SDK   │ ───────────────▶ │ otari_gateway      │ ────────────▶ │ api.otari.ai  │
│ curl / 应用  │ ◀─────────────── │ :8077  /v1/*       │ ◀──────────── │ /api/v1       │
└──────────────┘   JSON / SSE     └─────────┬──────────┘               └───────────────┘
                                            │
                       ┌────────────────────┴─────────────────────┐
                       │ accounts.jsonl       (Key 池)            │
                       │ gateway_state.json   (健康状态/绑定)     │
                       │ WebUI  :8077/        (控制台)            │
                       └──────────────────────────────────────────┘
```

## 目录结构

```
.
├── otari_gateway/             # 网关包
│   ├── __init__.py            # 版本号
│   ├── __main__.py            # python -m otari_gateway
│   ├── config.py              # 默认值、环境变量/文件加载、校验
│   ├── pool.py                # Key 池、选路、风险控制、后台线程
│   ├── server.py              # HTTP 路由、/v1 代理、管理 API、CLI
│   ├── upstream.py            # 上游请求头、代理轮换、钱包查询
│   └── webui.py               # 内置单页控制台
├── config.example.json        # 网关配置模板
├── Dockerfile
├── docker-compose.yml
├── tests/                     # unittest 测试（仅标准库）
├── otari_waf.py               # ┐
├── otari_batch*.py            # │ 注册流水线
├── otari_mail_watch.py        # │
└── otari_verify_only.py       # ┘
```

## 快速开始

### Docker（推荐）

```bash
mkdir -p data
cp config.example.json data/gateway.json
$EDITOR data/gateway.json          # 必须设置 api_key 和 admin_password
cp /path/to/accounts.jsonl data/accounts.jsonl   # 可选，也可启动后在 WebUI 添加
docker compose up -d --build
```

浏览器打开 <http://localhost:8077/>，用 `admin_password` 登录。`api_key` 和
`admin_password` 为必填项，未设置时网关会拒绝启动。

镜像已设置 `GW_ACCOUNTS=/data/accounts.jsonl`、`GW_STATE=/data/gateway_state.json`、
`GW_CONFIG=/data/gateway.json`，compose 把 `./data` 挂载到 `/data`。环境变量优先级高于
配置文件，因此这些路径始终位于容器内 `/data`。

### 裸机运行

```bash
cp config.example.json gateway.json
$EDITOR gateway.json               # 设置密钥；路径默认相对当前目录
python3 -m otari_gateway --check   # 校验配置和账号文件后退出
python3 -m otari_gateway           # http://127.0.0.1:8077/
```

只需 Python 3.10+，无需安装任何第三方包。

## 账号文件

每行一个 JSON 对象，只有 `api_key` 必填；`password` 用于刷新余额，
`balance`/`welcome_credit` 用于初始化显示余额。

```json
{"email":"a@example.com","password":"...","api_key":"otk_...","balance":0.0}
{"email":"b@example.com","password":"...","api_key":"otk_..."}
```

文件 mtime 变化时会自动重新加载，因此运行中可以直接增删 Key。也可以在 WebUI 中
「添加账号」：单个表单填写，或批量粘贴多行 JSON，写入后立即生效；重复的 `api_key`
会被跳过，不会覆盖已有账号。

## 客户端调用

```bash
curl http://localhost:8077/v1/chat/completions \
  -H "Authorization: Bearer $GW_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "google/gemini-2.5-flash",
    "messages": [{"role": "user", "content": "你好"}],
    "stream": true
  }'
```

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8077/v1", api_key="...")
resp = client.chat.completions.create(
    model="google/gemini-2.5-flash",
    messages=[{"role": "user", "content": "你好"}],
)
```

```js
import OpenAI from "openai";

const client = new OpenAI({ baseURL: "http://localhost:8077/v1", apiKey: "..." });
```

### 会话粘性

会话 Key 按以下优先级生成：

1. 请求头 `X-Conversation-Id` / `X-Conversation-ID`
2. JSON body 里的 `metadata.conversation_id`（或 `conversationId`）
3. JSON body 顶层的 `conversation_id`
4. `metadata.user_id`
5. 前两条消息的哈希（无状态客户端也能粘住）

绑定默认持续 `sticky_ttl` 秒（30 分钟）。粘性期间该会话固定使用同一个上游 Key，
有利于上游 prefix cache 命中。

## API

| 方法 | 路径 | 鉴权 | 用途 |
|---|---|---|---|
| `GET` | `/` | 否 | WebUI 控制台 |
| `GET` | `/healthz` | 否 | 存活探针 + 池统计（Docker HEALTHCHECK 使用） |
| `POST` | `/admin/login` | 否 | 校验 WebUI 密码 |
| `GET` | `/admin/stats` | 是 | Key 池明细、计数器、60 分钟序列、日志 |
| `POST` | `/admin/strategy` | 是 | 切换选路策略（`{"strategy": "..."}`） |
| `POST` | `/admin/refresh-balance` | 是 | 后台刷新余额 |
| `POST` | `/admin/accounts` | 是 | 添加账号：单个对象或 `{"accounts": [...]}`，写入 `accounts.jsonl` |
| `GET` | `/v1/models` | 是 | 上游模型列表（缓存 `cache_models_ttl`） |
| `POST` | `/v1/chat/completions` | 是 | 聊天补全，支持流式 |
| `POST` | `/v1/*` | 是 | 其它 JSON/multipart 端点透传 |

**鉴权** —— `/v1/*` 和 `/admin/*` 都接受
`Authorization: Bearer <api_key 或 admin_password>`（常量时间比较）。WebUI 用
`admin_password` 登录后复用它作为 Bearer token，因此 `admin_password` 可以与
`api_key` 不同。`/healthz`、`/`、`/admin/login` 不需要 token。

## WebUI

用 `admin_password` 登录 `/`。面板展示：

- 账号总数、可用 Key、冷却/熔断/禁用数量、总余额、请求/错误总数
- 最近 60 分钟请求趋势
- Key 池明细：余额、状态、并发、权重、RPM、请求/错误计数、最后使用时间
- 最近 80 条请求日志

另外提供：

- **添加账号**：单个表单（API Key 必填，邮箱/密码/余额可选）或批量导入（每行一个
  JSON），写入 `accounts.jsonl` 后立即生效，重复 Key 自动跳过
- **搜索过滤**：按邮箱 / Key / 状态即时筛选 Key 池
- 策略选择器（重启后仍生效）、手动刷新余额、聊天测试面板（可填 conversation id
  验证粘性）
- 操作结果 toast 提示；token 保存在 `sessionStorage`，刷新页面无需重新登录，遇到
  `401` 会自动弹出登录框

## 配置

`gateway.json` 可选：`api_key` / `admin_password` 也可以通过环境变量 `GW_KEY` /
`GW_ADMIN_PASSWORD` 提供，但两者必须设置。优先级：**内置默认值 < `gateway.json` <
环境变量**。未知配置项会被忽略并记录警告；`proxy_rotate_on_fail` 为兼容旧配置保留
但不再使用。

### 服务与鉴权

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `api_key` | （必填） | 客户端 Bearer token；未设置时拒绝启动，占位值会触发警告 |
| `admin_password` | （必填） | WebUI 登录密码；也可作为 Bearer token；未设置时拒绝启动 |
| `host` | `0.0.0.0` | 监听地址 |
| `port` | `8077` | 监听端口 |
| `max_body_bytes` | `67108864` | 请求体上限（64 MiB） |
| `log_level` | `INFO` | 日志级别 |

### 存储与上游

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `accounts_path` | `accounts.jsonl` | Key 池文件（JSONL，热加载） |
| `state_path` | `gateway_state.json` | 持久化健康状态、绑定、计数器、策略覆盖 |
| `upstream_base` | `https://api.otari.ai/api/v1` | 上游 API 地址 |
| `site_base` | `https://otari.ai/api/v1` | 钱包登录使用的站点地址 |
| `upstream_ua` | `OpenAI/Python 1.109.1` | 上游 User-Agent |
| `upstream_timeout` | `600` | 上游请求超时（秒） |
| `models_timeout` | `30` | `/v1/models` 超时（秒） |
| `max_retries` | `8` | 每个请求最多尝试的 Key 数 |

### 选路与风险

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `selection_strategy` | `weighted` | `weighted` / `round_robin` / `sequential` |
| `top_n` | `5` | 加权抽签候选深度 |
| `max_in_flight_per_key` | `3` | 单 Key 并发上限 |
| `max_in_flight_global` | `16` | 全局并发上限 |
| `breaker_threshold` | `3` | 连续 `401/402/403` 多少次后熔断 |
| `breaker_cooldown` | `1800` | 熔断基础冷却（秒，指数增长） |
| `breaker_cooldown_max` | `21600` | 熔断冷却上限 |
| `degrade_threshold` | `5` | 连续失败多少次后降级 |
| `degrade_cooldown` | `600` | 降级窗口（受 `degrade_cooldown_max` 限制） |
| `degrade_cooldown_max` | `7200` | 降级窗口上限 |
| `soft_rate_cooldown` | `600` | `429` 后的冷却（不会缩短已有冷却） |
| `idle_weight_per_hour` | `0.5` | 每空闲 1 小时增加的权重 |
| `idle_weight_max` | `5.0` | 空闲权重上限 |
| `credit_floor` | `0.2` | 余额不高于该值的 Key 在还有更富余 Key 时跳过 |
| `sticky_ttl` | `1800` | 会话绑定 TTL（秒） |
| `max_rpm_per_key` | `60` | 单 Key 每分钟请求数 |
| `cache_models_ttl` | `600` | `/v1/models` 缓存时间（秒） |
| `prompt_cache_key` | `true` | 为聊天请求注入按会话隔离的 `prompt_cache_key` |

### 代理、余额与持久化

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `proxies` | `[]` | HTTP(S) 代理列表，轮询使用；失败代理会冷却 |
| `proxy_fail_threshold` | `2` | 代理失败多少次后冷却 |
| `proxy_cooldown` | `300` | 代理冷却时间（秒） |
| `balance_refresh_min` | `30` | 后台余额刷新间隔（分钟） |
| `balance_refresh_limit` | `60` | 每轮最多刷新账号数 |
| `balance_refresh_workers` | `2` | 每轮并行登录数 |
| `balance_timeout` | `30` | 钱包请求超时（秒） |
| `state_save_interval` | `10` | 脏状态落盘间隔（秒） |

### 环境变量

| 变量 | 覆盖配置项 |
|---|---|
| `GW_KEY` | `api_key` |
| `GW_ADMIN_PASSWORD` | `admin_password` |
| `GW_HOST` | `host` |
| `GW_PORT` | `port` |
| `GW_ACCOUNTS` | `accounts_path` |
| `GW_STATE` | `state_path` |
| `GW_LOG_LEVEL` | `log_level` |
| `GW_BALANCE_REFRESH_MIN` | `balance_refresh_min` |
| `GW_CONFIG` | 配置文件路径（默认 `./gateway.json`） |

## 池化与风险控制

- **加权选路** —— 每个候选权重为
  `1 + min(空闲小时数 × idle_weight_per_hour, idle_weight_max)`；余额低于地板的 Key
  权重乘以 0.15。权重最高的 `top_n` 个候选进入加权抽签。
- **余额地板** —— 余额不高于 `credit_floor`（或非正数）的 Key，在还有更富余的可用
  Key 时会被跳过；如果它们是唯一候选，仍会承接流量。
- **熔断** —— 连续 `401/402/403` 超过阈值后，冷却时间按指数增长；多个冷却取更晚的
  截止时间，不会叠加。连续失败足够多时 Key 会被标记为 `disabled`。
- **降级** —— 连续普通失败达到阈值后进入限时降级窗口；窗口内需要新的连续失败才会
  再次触发。
- **重试** —— `401/402/403/408/429/5xx` 会换 Key 重试；其它状态码原样返回。所有
  Key 都失败时返回最后一个上游错误（池为空时返回 `503`）。
- **粘性 + 缓存** —— 同一会话固定同一 Key，且 `prompt_cache_key` 稳定，上游 prefix
  cache 可以持续命中。

## 运维

- `python3 -m otari_gateway --check` —— 输出配置路径、账号数、策略和校验问题；配置
  错误时退出码为 `1`。
- `python3 -m otari_gateway --version` —— 查看版本。
- `GET /healthz` —— 无需鉴权的轻量探针（状态、Key 数量、并发、运行时长），Docker
  镜像用它做 `HEALTHCHECK`。
- 状态在变脏后每 `state_save_interval` 秒原子写入 `state_path`，收到
  `SIGINT`/`SIGTERM` 时也会保存。
- 通过 WebUI/管理 API 修改的策略会写入状态文件（`strategy_override`），重启后仍然
  生效；想恢复配置文件里的默认值，从 `gateway_state.json` 删除该字段（或删除整个
  状态文件）即可。
- 日志通过标准 `logging` 输出到 stderr；用 `log_level` 或 `GW_LOG_LEVEL=DEBUG`
  提高详细程度。

## 常见问题

**WebUI 能登录，但接口返回 401？**
确认请求头是 `Authorization: Bearer <api_key 或 admin_password>`，管理接口和 `/v1/*`
都同时接受这两个值。

**返回 `503 no available key`？**
说明当前没有可用 Key：池为空、全部处于冷却/熔断/禁用、达到并发上限或单 Key RPM
限制。查看 `/admin/stats` 的 `pool` 字段和 Key 状态。

**余额一直是 0 或不再更新？**
`accounts.jsonl` 中的账号需要 `password` 字段；余额刷新会登录 `site_base` 读取钱包。
后台默认每 30 分钟刷新一次，也可以在 WebUI 手动刷新。

**修改了 `gateway.json` 为什么不生效？**
环境变量优先级更高；另外策略可能被 `gateway_state.json` 里的 `strategy_override`
覆盖。检查 `--check` 输出的配置路径。

**Docker 数据放在哪？**
`docker-compose.yml` 把 `./data` 挂载到容器 `/data`，其中包含 `accounts.jsonl`、
`gateway.json` 和 `gateway_state.json`。

**Key 熔断后多久恢复？**
基础冷却 30 分钟，按连续失败次数指数增长，最长 6 小时。连续失败过多会被标记为
`disabled`，需要人工处理账号或 Key。

## 注册流水线

| 文件 | 用途 |
|---|---|
| `otari_waf.py` | 通过 CDP 在无头 Chrome 中运行 AWS WAF `challenge.js`，生成 `x-aws-waf-token`。 |
| `otari_signup_probe.py` | 单账号端到端探测：注册 → 轮询邮箱 → 验证 → 会话 → Key → 钱包。 |
| `otari_verify_only.py` | 补救工具：对已注册地址执行验证 + 取 Key + 查钱包。 |
| `otari_batch.py` | 顺序批量运行器（简单、较慢）。 |
| `otari_batch_fast.py` | 流水线运行器：注册 worker + 验证 worker 并行，可断点续跑、自适应节奏、Chrome 自愈、每 worker 独立代理。 |
| `otari_mail_watch.py` | 监控上游邮件恢复情况，恢复后自动重启批量任务。 |
| `otari_webui_shot.py` | 开发工具：截取网关控制台页面。 |

流水线需要一个 HTTP 中转服务 `http://127.0.0.1:7777/api/mail`，接收
`{"email", "url", "refresh_token"}` 并代理 Microsoft Graph；脚本只需要返回 JSON
消息列表。准备 4 列邮箱文件
`email----password----client_id----refresh_token` 后运行：

```bash
python3 otari_batch_fast.py --limit 10 --pace 50
```

上游行为备注（实测）：

- 注册必须走同源 `https://otari.ai/api/v1/auth/signup`；API host 会返回
  `signup_verification_required`。
- 必须携带有效的 `x-aws-waf-token`；静默 challenge 可在无头浏览器中通过。
- 验证邮件来自 `no-reply@mozilla.ai`，链接形如
  `https://otari.ai/dashboard/verify-email?region=us#token=...`。
- 对未验证地址重复注册会让旧链接失效 —— 务必按 `receivedDateTime` 过滤。
- 上游邮件投递有独立限速；卡住时重试无用（见 `otari_mail_watch.py`）。
- `POST /api/v1/keys` 仅限运营方；用户建 Key 用
  `POST /api/v1/organizations/me/keys`。

## 开发与测试

```bash
python3 -m unittest discover -s tests -v   # 55 个测试，仅标准库
python3 -m compileall otari_gateway tests  # 字节码编译检查
python3 -m otari_gateway --check           # 配置/账号文件自检
```

测试覆盖：配置优先级与校验、池选路与风险控制、会话 Key 提取、状态往返、代理轮换、
HTTP 层（health、WebUI、管理鉴权、登录、策略、账号添加/批量导入、请求校验），以及
针对本地假上游的完整代理链路（重试换 Key、错误透传、SSE 流式、模型缓存、`/v1/*`
通用透传）。

## 免责声明

仅供研究与互操作性测试。请遵守目标服务的服务条款和当地法律，使用后果由你自行承担。

## Turnstile-era pipeline (2026-12-08)

otari switched AWS WAF -> Cloudflare Turnstile and rejects tokens minted from
mainland-China egress IPs server-side. The WAF scripts are obsolete. The
working pipeline drives a real Chrome on Xvfb through foreign clash exits with
pure xdotool X11 input (no CDP):

- `otari_xdo_runner.py` - N lanes (Xvfb display + long-lived Chrome + proxy
  exit each). Detects the Turnstile widget via its orange Cloudflare logo
  before clicking (clicking early hits the GitHub button), submits the form,
  success = window title "Check your email". Rows -> xdo_signups.jsonl.
- `otari_xdo_verify.py` - tails xdo_signups.jsonl, fetches the verification
  mail from Graph, verifies, mints a key, appends accounts.jsonl.
- `xdo_watchdog.sh` / `otari_credit_probe.sh` (deployed alongside) - watchdog
  with PAUSED flag; credit probe that auto-resumes the full run if the
  welcome-credit campaign ever returns.

Note: otari stopped granting the $2 welcome credit at 2026-12-08 04:20 CST.
