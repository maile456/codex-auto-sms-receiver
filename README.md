<div align="center">

# ⚡ Codex Auto SMS Receiver

**面向自有 / 已授权 ChatGPT 账号的高性能 Codex OAuth 自动接码与凭证管理控制台**

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![WSGI](https://img.shields.io/badge/Server-Flask%20%2B%20Waitress-000000?logo=flask&logoColor=white)](https://flask.palletsprojects.com/)
[![Browser Fallback](https://img.shields.io/badge/409%20Fallback-CloakBrowser%20%2F%20Roxy-46D5A7)](https://github.com/maile456/codex-auto-sms-receiver)
[![Tests](https://img.shields.io/badge/Tests-113%20Passing-2EA043)](#测试)
[![License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Protocol 协议直连 · 分国限价优先队列 · 缺货/409 自动兜底闭环 · 内置两跳链式代理 · 千级账号流畅调度

[功能亮点](#-核心架构与亮点) · [界面预览](#-界面预览) · [快速部署](#-快速开始) · [配置参考](#-环境变量参考) · [安全说明](#-数据安全与合规声明)

</div>

> [!IMPORTANT]
> 本项目**仅处理由使用者本人持有或已获得明确授权的现有 ChatGPT 账号**，不包含任何账号注册入口，也不会创建新账号。请严格遵守相关服务条款及所在地区的法律法规。

---

## 🎯 核心架构与亮点

### 全自动闭环调度架构

```mermaid
flowchart LR
    A["导入已有账号<br/>Outlook / URL / 密码+TOTP"] --> B["Protocol 协议直连<br/>多代理池轮询"]
    B --> C{"需要手机验证?"}
    C -- 否 --> H["OAuth 回调换 Token<br/>归档凭证 + 刷新额度"]
    C -- 是 --> D["主接码平台<br/>HeroSMS 分国限价队列 / Getatext"]
    D -- "Getatext 缺货" --> E["同会话无缝回退<br/>HeroSMS 优先队列"]
    D -- "遇 409 session_invalid" --> F["自动降级 CloakBrowser<br/>严格单槽并发防爆内存"]
    D -- "遇限流 send_limited" --> G["一键冷却重跑队列<br/>后台定时自动重试"]
    E --> H
    F --> H
    G -. 冷却到期 .-> B
```

### 为什么好用

| 模块 | 核心能力 |
| --- | --- |
| **📱 双接码平台 + 分国独立限价** | 同时支持 **HeroSMS**（最多 10 国拖拽优先队列，**支持每个国家单独设置价格上限**，如西班牙 `≤$0.10` → 泰国 `≤$0.13`）与 **Getatext**；Getatext 缺货时同会话无缝回退 HeroSMS；顶部实时展示双平台余额并支持低余额预警。 |
| **🛡️ 409 闭环兜底 + 限流冷却** | 默认走高性能 `protocol` 协议直连；遇 OpenAI `409 (session_invalid)` 时自动退化至 **CloakBrowser 反指纹浏览器** 补跑（严格单槽并发 1，防撑爆内存）；遇 `phone_rate_limited` 可一键加入后台 **15 分钟冷却重跑队列**，关掉网页也会按时自动执行。 |
| **🔗 内置两跳链式代理引擎** | 纯 Python `asyncio` 内置转发器，**无需 SSH 或外部脚本**：直接在 WebUI 配置「第一跳中转（Clash / Mihomo）」+「第二跳住宅代理（支持 `host:port:user:pass` 等常见格式）」，一键启动并自动写入 `PROXY_POOL`；配合可视化代理卡片、并发测活（延迟 + 出口 IP）与一键踢废。 |
| **⚡ 千级账号级性能优化** | 服务端内存指纹缓存 + `ETag / 304 Not Modified`（无变更零重算、零流量）；首页 HTML 预渲染与预压缩缓存；日志按文件 `(mtime, size)` 增量解析；前端定时轮询切换至轻量 `/api/status` + 服务端分页 `/api/accounts` + **单行 DOM 原地局部更新**，运行中零闪烁。 |
| **📊 成本看板与库存管理** | 实时统计 **今日花费**、**单号成功成本**、**余额预估可跑账号数**；支持 Codex 原始 JSON（ZIP）与 Sub2API `sub2api-data` 导出；账号库存横向展示套餐、Plus 到期日、动态额度窗口与导出计数；支持单账号一键日志弹窗、素材页实时 2FA 动态码与快捷复制。 |
| **🔐 生产级安全部署** | 内置 `Waitress` 生产级 WSGI + Gzip 自动压缩；支持 `WEBUI_AUTH_CODE` 管理员密码登录与会话 Cookie 保护；日志自动脱敏（隐藏 Key / Token / OTP / 手机号）。 |

---

## 🖼️ 界面预览

| 账号导入与批量任务工作区 | 接码统计、成本看板与号码明细 |
| :---: | :---: |
| ![账号导入与任务工作区](docs/images/dashboard-import.png) | ![接码统计与号码明细](docs/images/sms-statistics-redacted.png) |

> *注：预览图中的账号素材均为占位内容，号码明细已做匿名化脱敏处理。*

---

## 🚀 快速开始

### 环境要求
- **Python 3.10+**（推荐 3.11 / 3.12）
- HeroSMS 和/或 Getatext API Key
- 可访问 OpenAI 与接码平台的网络环境（或直接通过 WebUI 内置的代理池 / 链式代理配置）
- *（可选）* 如需启用 409 自动退化 CloakBrowser 兜底，安装 `pip install cloakbrowser`

### 1. 克隆并安装依赖

```bash
git clone https://github.com/maile456/codex-auto-sms-receiver.git
cd codex-auto-sms-receiver

python3 -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. 初始化配置

```bash
cp .env.example .env             # Windows PowerShell: Copy-Item .env.example .env
```

本地运行可直接跳过手改 `.env`，启动后按 WebUI 顶部的 **4 步首次配置进度条**（`接码 Key → 国家队列 → 代理网络 → 一键自检`）可视化完成全部配置。

> [!TIP]
> 若部署在云服务器上并监听 `0.0.0.0`，请务必先在 `.env` 中设置 `WEBUI_AUTH_CODE=你的强密码` 以启用管理员鉴权。

### 3. 启动服务

```bash
# 本机启动
python app.py --host 127.0.0.1 --port 5015
```

浏览器访问 **<http://127.0.0.1:5015>**。

<details>
<summary><b>🐧 Linux 云服务器 systemd 守护进程部署示例（点击展开）</b></summary>

创建 `/etc/systemd/system/codex-auto-sms-receiver.service`：

```ini
[Unit]
Description=Codex Auto SMS Receiver
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/codex-auto-sms-receiver
ExecStart=/opt/codex-auto-sms-receiver/.venv/bin/python app.py --host 0.0.0.0 --port 5015
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```

启用并启动：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now codex-auto-sms-receiver
sudo systemctl status codex-auto-sms-receiver
```

</details>

---

## 📥 账号导入格式

WebUI 支持 **「自动识别」** 混合粘贴，也可手动指定来源：

| 导入类型 | 每行格式 | 说明 |
| --- | --- | --- |
| **密码 + TOTP 2FA** | `email----ChatGPT密码----Base32密钥` 或 `email\|密码\|密钥` | 本机按 TOTP 标准生成动态码，支持 `protocol` 与 `cloak` 兜底 |
| **Outlook / Hotmail** | `email----邮箱密码----clientId----refreshToken` | 默认直连 Microsoft Graph 读取验证码，不经第三方中转 |
| **通用验证码 URL** | `email----https://example.com/code` | 支持纯文本 / JSON / HTML 收件箱，详见 [取码 URL 规范](docs/邮箱取码URL接入规范.md) |
| **iCloud 取码 API Key** | `email----API_KEY` | 本机自动构造 HTTPS 查询地址 |

> 其他本机系统可通过标准化 HTTP 接口对接任务提交与状态查询，详见 [INTEGRATION_README.md](docs/INTEGRATION_README.md)。

---

## ⚙️ 环境变量参考

绝大部分参数均可直接在 WebUI「接码配置」的 **4 个分类标签（接码平台 / 代理网络 / 登录驱动 / 高级设置）** 中可视化修改并统一保存。

<details>
<summary><b>📋 完整 .env 环境变量清单（点击展开）</b></summary>

| 分类 | 变量名 | 说明 | 默认值 |
| --- | --- | --- | --- |
| **服务与安全** | `WEBUI_HOST` / `WEBUI_PORT` | 监听地址与端口 | `127.0.0.1` / `5015` |
| | `WEBUI_AUTH_CODE` | 管理员登录密码（监听 `0.0.0.0` 时强烈建议设置） | 空 |
| **接码平台** | `SMS_PROVIDER` | 主接码平台：`hero` 或 `getatext` | `hero` |
| | `HERO_SMS_API_KEY` | HeroSMS API Key | 空 |
| | `HERO_SMS_COUNTRIES` | 国家 ID 优先队列（最多 10 个，如 `56,52`） | `33` |
| | `HERO_SMS_COUNTRY_MAX_PRICES` | 按国家独立限价（如 `56:0.10,52:0.13`） | 空 |
| | `HERO_SMS_MAX_PRICE` | 全局单号最高价（未设分国限价时生效） | `0.11` |
| | `GETATEXT_API_KEY` | Getatext API Key | 空 |
| | `SMS_FALLBACK_HERO_ON_NO_NUMBERS` | Getatext 缺货时自动无缝回退 HeroSMS（`1`/`0`） | `1` |
| **驱动与兜底** | `CODEX_OAUTH_DRIVER` | OAuth 驱动：`protocol` / `cloak` / `roxy` | `protocol` |
| | `AUTO_CLOAK_FALLBACK_ON_409` | 遇 409 自动降级 CloakBrowser 兜底（`1`/`0`） | `1` |
| | `CLOAK_HEADLESS` / `CLOAK_LICENSE_KEY` | CloakBrowser 无头开关 / 可选商业授权 Key | `1` / 空 |
| **代理与调度** | `PROXY_POOL` | 多代理池（JSON 数组 / 逗号 / 换行分隔） | 空（直连） |
| | `CODEX_JOB_TIMEOUT_SECONDS` | 单账号执行硬超时（120–3600 秒） | `600` |
| | `CODEX_PIPELINE_MAX_CONCURRENCY` | 流水线并发上限（1–20） | `10` |
| | `SMS_RETRY_FRAUD_GUARD` / `SMS_RETRY_SMS_TIMEOUT` | 风控拒发 / 收码超时换号上限（1–10） | `2` / `3` |

</details>

---

## 🗂️ 项目结构

```text
codex-auto-sms-receiver/
├── app.py                          # 应用入口（Waitress / Flask）
├── src/
│   ├── webapp.py                   # WebUI 后端 API、ETag/304 缓存、冷却调度与鉴权
│   ├── codex_service.py            # 流水线并发调度、409 Cloak 兜底与单槽并发控制
│   ├── codex_worker.py             # 独立子进程 Worker 执行器
│   ├── hero_sms.py                 # HeroSMS 分国限价队列与取码适配器
│   ├── getatext_sms.py             # Getatext 接码适配器
│   ├── proxy_chain.py              # 内置 asyncio 两跳链式代理引擎
│   ├── codex_quota.py              # 多代理池额度与 Plus 套餐查询
│   ├── artifact_store.py           # 凭证归档、脱敏日志、增量解析缓存与成本统计
│   └── sms_config.py               # .env 原子读写与配置校验
├── manager/
│   ├── sms_retry_policy.py         # 智能换号 / 风控熔断 / 409 会话失效分类器
│   └── sms_runtime_overlay.py      # 接码运行时覆盖层（含 Getatext 缺货无缝回退）
├── templates/                      # 单页响应式深色控制台与管理员登录页
├── tests/                          # 113 项自动化单元测试套件
└── vendor/turb-gpt-free-register/  # 上游 OAuth / Sentinel / Cloak 运行时快照
```

---

## 🧪 测试

```bash
python -m pytest -q
```

测试套件共 **113 项核心用例**，完整覆盖：
- `ETag / 304` 内存缓存、`/api/status` 轻量轮询、`/api/accounts` 服务端真分页与搜索
- 日志增量解析缓存与成本看板指标（`today_cost` / `cost_per_verified`）
- 内置两跳链式代理转发启动/停止与多格式代理标准化
- 409 自动退化 CloakBrowser 兜底、单槽并发限制与 Getatext 缺货无缝回退 HeroSMS
- 限流冷却自动重跑调度、凭证导出、日志脱敏与「无注册入口」安全边界

---

## 🔒 数据安全与合规声明

以下本地敏感数据均已通过 `.gitignore` 严格排除，**请勿提交到任何公开仓库**：

```text
.env                         # API Key、管理密码、代理池配置
data/mailboxes.json          # 账号登录素材
data/proxy-chain.json        # 链式代理上游账号与密码
data/codex_accounts/         # Codex OAuth 凭证
logs/                        # 运行与 OAuth 日志
```

### 上游与免责声明
- 本项目内置了 [`myfanhua/turb-gpt-free-register`](https://github.com/myfanhua/turb-gpt-free-register)（`9e00a7b0a8cf9e77edc265c1883f68f1a321b2da`）的 OAuth 运行时快照，仅调用 `core.codex_oauth.run_codex_oauth()`，未接入任何注册入口（详见 [`UPSTREAM.md`](vendor/turb-gpt-free-register/UPSTREAM.md)）。
- 本项目为非官方开源工具，与 OpenAI、ChatGPT、Codex、HeroSMS 或 Getatext 无任何隶属或背书关系。使用者需自行承担账号授权、费用及合规责任。
