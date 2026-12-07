# Codex Auto SMS Receiver

基于 **HeroSMS / Getatext** 与 **Protocol + CloakBrowser 自动兜底闭环** 的 Codex 自动接码与 OAuth 登录控制台，支持邮箱 OTP、密码 + TOTP 2FA、多代理池测活与管理、批量流水线任务、凭证导出、额度查询及脱敏日志审计。

> [!IMPORTANT]
> 本项目只处理由使用者本人持有或已获得明确授权的现有 ChatGPT 账号，不创建账号，也不包含任何注册入口。请遵守相关服务条款及所在地区的法律法规。

## 界面预览

### 账号导入与任务工作区

![账号导入与任务工作区](docs/images/dashboard-import.png)

### 接码统计与号码明细

![接码统计与号码明细](docs/images/sms-statistics-redacted.png)

> 预览图中的账号素材均为占位内容，号码明细已经匿名化处理。

## 核心亮点

### 1. 双接码平台 + 实时余额监控
- 同时支持 **HeroSMS**（最多 10 个国家 ID 优先队列、价格区间、库存目录搜索）与 **Getatext**（美国高质量号码）。
- 顶部导航栏内置 **双平台实时余额胶囊**（HeroSMS / Getatext），低余额（`< $0.50`）自动高亮预警，点击可手动刷新。

### 2. Protocol 优先 + 409 自动退化 CloakBrowser 闭环兜底
- 默认采用高性能 `protocol` 协议直连，低资源占用、支持多路并发。
- 当开启 `AUTO_CLOAK_FALLBACK_ON_409=1` 时，若协议登录在 `/add-phone` 阶段遇到 OpenAI `409 (session_invalid)` 风控，系统自动将该账号降级切入 **CloakBrowser 反指纹浏览器 + HeroSMS** 重跑，无需人工干预即可完成闭环。
- 内置 **单槽并发保护**：无论是自动 409 兜底还是手动选择 `cloak` 驱动，CloakBrowser 实例始终严格限制为 **最大 1 并发**，避免多开无头浏览器撑爆服务器内存。
- 支持 **CloakBrowser 接码状态自动识别**（完成手机 OTP 回调或跳过验证页后准确标记 `已接码`，并在列表中显示 `Cloak 兜底` 标识）。

### 3. 多代理池调度、并发测活与一键清废
- `PROXY_POOL` 支持 JSON 数组、逗号或换行配置多条 `http/https/socks5` 代理。
- **OAuth 登录、接码风控重试、账号额度查询（`codex_quota`）** 均自动接入代理池并支持失败切换重试。
- WebUI 内置代理池管理：**并发测活（返回延迟与出口 IP）** 与 **一键踢除失效节点**，无需手改 `.env`。

### 4. WebUI 性能与交互体验优化
- **生产级 WSGI + Gzip 压缩**：内置 `Waitress` 服务与自动 Gzip 压缩（首页体积压缩约 75%）。
- **智能可见性轮询**：任务运行中 2 秒刷新、空闲降频至 10 秒、浏览器标签页隐藏时自动暂停轮询，切回立即同步。
- **高效运维工具**：
  - 状态快捷筛选胶囊（全部 / 待处理 / 运行中 / 成功 / 失败 / 未接码）+ `/` 快捷键快速聚焦搜索框。
  - 账号行一键打开 **最新运行日志弹窗**，自动高亮错误/警告/成功关键行。
  - **素材弹窗** 支持一键复制账号、密码、实时倒计时 2FA 验证码（HTTP 环境兼容）。
  - 支持 **一键复制已选邮箱**、可折叠导入面板（记忆折叠状态）、流水线完成自动汇总提示并刷新额度。

### 5. 凭证管理、库存与安全访问
- **多格式导入**：Outlook（Graph 直连）、iCloud 取码 API Key、通用验证码 URL（HTML/JSON/文本）、账号密码 + TOTP 2FA（本机生成验证码）。
- **多格式导出**：Codex 原始 JSON（ZIP）、Sub2API `sub2api-data` JSON（优先写入 Plus 到期时间），以及按原始导入格式分组导出账号素材（支持区分 `未接码 / 已接码`）。
- **卖家库存视图**：横向展示套餐、Plus 剩余天数/到期日、动态额度窗口、进度条、重置倒计时与导出计数。
- **管理员鉴权**：支持配置 `WEBUI_AUTH_CODE` 开启密码登录与会话 Cookie 保护，便于在云服务器安全部署。

## 工作流程

```text
导入已有账号登录素材（Outlook / 取码 URL / 密码 + TOTP 2FA）
        ↓
Protocol 协议登录 OpenAI 授权页并自动完成邮箱 OTP / 2FA
        ↓
需要手机验证 → 调用 Getatext / HeroSMS 取号并提交短信验证码
        ↓
若遇 409 session_invalid（且开启 AUTO_CLOAK_FALLBACK_ON_409=1）
        └─► 自动降级 CloakBrowser + HeroSMS（单槽排队）完成闭环
        ↓
完成 Codex OAuth 回调，本地归档凭证、接码状态、额度与脱敏日志
```

## 环境要求

- Python 3.10 或更高版本（推荐 3.11 / 3.12）
- 可正常访问 OpenAI、Microsoft Graph 及接码平台的网络环境（或配置 `PROXY_POOL`）
- HeroSMS 和/或 Getatext API Key
- 如需启用 **409 自动退化 CloakBrowser 兜底**，需安装 `cloakbrowser` 及 Chromium 运行依赖
- 一个或多个由你本人持有或已获授权的现有 ChatGPT 账号

## 快速开始

### 1. 安装依赖

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Linux / macOS：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

如需启用 CloakBrowser 兜底（可选）：

```bash
pip install cloakbrowser
```

### 2. 创建本地配置

```bash
cp .env.example .env
# PowerShell: Copy-Item .env.example .env
```

编辑 `.env`（或在 WebUI 的接码配置页填写），常用配置如下：

```dotenv
# 监听与安全（服务器部署请务必配置 WEBUI_AUTH_CODE）
WEBUI_HOST=127.0.0.1
WEBUI_PORT=5015
WEBUI_AUTH_CODE=your_strong_password

# 主接码平台：hero 或 getatext
SMS_PROVIDER=hero
HERO_SMS_API_KEY=your_hero_api_key
HERO_SMS_COUNTRIES=33,187
HERO_SMS_MAX_PRICE=0.11

# 可选：Getatext
GETATEXT_API_KEY=

# 409 自动退化 CloakBrowser 兜底
CODEX_OAUTH_DRIVER=protocol
AUTO_CLOAK_FALLBACK_ON_409=1
CLOAK_HEADLESS=1

# 可选：多代理池（JSON 数组）
PROXY_POOL=["http://user:pass@host1:port","http://user:pass@host2:port"]
```

### 3. 启动服务

本地开发 / Windows 启动：

```powershell
python app.py --host 127.0.0.1 --port 5015
```

浏览器访问：<http://127.0.0.1:5015>

> [!TIP]
> 本机运行默认不设登录密码时仅允许回环地址访问；如需部署到云服务器并监听 `0.0.0.0`，请务必在 `.env` 中设置 `WEBUI_AUTH_CODE`，服务将自动启用管理员登录鉴权，并推荐使用 HTTPS 反向代理。

### 4. Linux 服务器 `systemd` 部署示例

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

启用并启动服务：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now codex-auto-sms-receiver
sudo systemctl status codex-auto-sms-receiver
```

## 账号导入格式

| 导入类型 | 每行格式 | 说明 |
| --- | --- | --- |
| Outlook | `email----邮箱密码----clientId----refreshToken` | 默认直连 Microsoft Graph 读取验证码 |
| iCloud 取码 API Key | `email----API_KEY` | 本机自动构造 HTTPS 查询地址 |
| 通用验证码 URL | `email----https://example.com/code` | 支持纯文本、JSON 及网页收件箱，详见 [邮箱取码 URL 接入规范](docs/邮箱取码URL接入规范.md) |
| 密码 + TOTP 2FA | `email\|ChatGPT密码\|Base32格式2FA密钥` | 本机按 TOTP 标准生成动态码，支持 `protocol` 与 `cloak` 兜底 |

其他本机项目可通过接口提交邮箱并查询任务状态，详见 [邮箱任务对接 README](docs/INTEGRATION_README.md)。

## 关键环境变量参考

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `WEBUI_HOST` / `WEBUI_PORT` | WebUI 监听地址与端口 | `127.0.0.1` / `5015` |
| `WEBUI_AUTH_CODE` | 管理员登录密码（远程访问必填） | 空 |
| `CODEX_OAUTH_DRIVER` | OAuth 驱动：`protocol` / `cloak` / `roxy` | `protocol` |
| `AUTO_CLOAK_FALLBACK_ON_409` | 遇 409 会话失效自动切换 CloakBrowser 兜底（`1`/`0`） | `1` |
| `SMS_PROVIDER` | 主接码平台：`hero` / `getatext` | `hero` |
| `HERO_SMS_API_KEY` | HeroSMS API Key | 空 |
| `HERO_SMS_COUNTRIES` | HeroSMS 国家 ID 优先队列（最多 10 个，逗号分隔） | `33` |
| `HERO_SMS_MAX_PRICE` | HeroSMS 单号最高价格 | `0.11` |
| `GETATEXT_API_KEY` | Getatext API Key | 空 |
| `SMS_FALLBACK_HERO_COUNTRY` | 409 兜底回退 HeroSMS 时使用的国家 ID | `187` |
| `SMS_FALLBACK_HERO_MAX_PRICE` | 409 兜底回退 HeroSMS 时的最高价格 | `0.5` |
| `PROXY_POOL` | 多代理池（JSON 数组 / 逗号 / 换行分隔） | 空（直连） |
| `CODEX_JOB_TIMEOUT_SECONDS` | 单账号执行硬超时（秒） | `600` |
| `CODEX_PIPELINE_MAX_CONCURRENCY` | 流水线最大并发上限（1～20） | `10` |

## 数据安全

以下敏感文件已通过 `.gitignore` 排除，仅保留在运行主机本地：

```text
.env                         本地配置、API Key、代理池与管理密码
data/mailboxes.json          账号登录素材
data/pipeline-state.json     流水线状态
data/codex_accounts/         Codex OAuth 凭证
logs/                        OAuth 与服务运行日志
ops/*.py, ops/*.sh, ops/*.txt 本地临时运维/诊断脚本
```

开源、备份或二次提交前，请务必确认以上路径未被加入版本控制。

## 项目结构

```text
app.py                         应用入口（Waitress / Flask）
src/                           WebUI 后端、任务调度、额度查询、双接码平台集成
manager/                       接码重试策略与运行时覆盖层
templates/                     WebUI 主控制台与管理员登录页
tests/                         自动化测试套件
vendor/turb-gpt-free-register/ OAuth、OTP、CloakBrowser 与 Sentinel 运行时快照
docs/                          接口规范与预览图
data/                          本地账号、状态与凭证（不入库）
logs/                          本地运行日志（不入库）
```

## 测试

```powershell
python -m pytest -q
```

核心测试覆盖：
- 409 自动退化 CloakBrowser 兜底与并发槽位限制（`tests/test_hero_fallback_409.py`）
- 接码重试策略与运行时覆盖层（`tests/test_sms_retry_policy.py`、`tests/test_sms_runtime_overlay.py`）
- Getatext 接入、账号导入与多代理池额度查询（`tests/test_getatext_and_import.py`、`tests/test_codex_quota.py`）
- WebUI 接口鉴权、日志脱敏、统计解析与凭证导出（`tests/test_webapp.py`）
- “不包含注册入口”运行边界校验（`tests/test_no_registration_boundary.py`）

## 上游说明

项目内置了 [`myfanhua/turb-gpt-free-register`](https://github.com/myfanhua/turb-gpt-free-register) 在提交 `9e00a7b0a8cf9e77edc265c1883f68f1a321b2da` 的运行快照及上游许可证。

本项目只调用 `core.codex_oauth.run_codex_oauth()`，不会调用账号注册入口。vendor 快照为保持上游导入兼容性保留了部分未使用模块，但这些模块没有接入本项目的 WebUI、任务调度或启动入口。具体信息参见 [`vendor/turb-gpt-free-register/UPSTREAM.md`](vendor/turb-gpt-free-register/UPSTREAM.md)。

## 免责声明

本项目是非官方工具，与 OpenAI、ChatGPT、Codex、HeroSMS 或 Getatext 不存在隶属、授权或背书关系。使用者应对账号权限、服务费用、数据安全及使用行为承担全部责任。
