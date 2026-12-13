# 飞友 MCP · 批量注册控制台

一个本地网页控制台：点「开始」就自动完成 **注册 → 收激活邮件 → 激活 → 登录取 token → 创建 API Key → 落库导表** 的全流程，单账号串行执行。

> 纯 HTTP 实现，**不启动浏览器、不需要验证码**。单账号约 90 秒。

---

## 快速开始

**macOS：双击 `启动控制台.command`**

首次会自动建 Python 环境、装依赖（约 30 秒），之后秒开。浏览器自动打开 `http://127.0.0.1:8777`。

或者命令行：

```bash
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
./.venv/bin/python webapp.py          # → http://127.0.0.1:8777
```

### 第一次使用要填两个东西

1. 打开 `config.yaml`，把 `mail.gmail.user` 和 `mail.alias.base_local` 改成你的 Gmail（例：`zhangsan@gmail.com` / `zhangsan`）
2. 页面上「应用密码」栏填一次 **16 位 Gmail 应用专用密码**

> 应用密码怎么拿：Gmail → 头像 → 管理 Google 账号 → 安全性 → 开启两步验证 → 搜索「应用专用密码」→ 创建 → 得到 16 位。
> 填一次会存到本地 `.gmail_pw`（权限 600），之后不用再填。

---

## 它到底做了什么

Gmail 会忽略邮箱名里的 `.` —— `zh.ang.san@gmail.com` 和 `z.hangsan@gmail.com` 都投递到同一个收件箱；而多数站点把带点的写法当成新邮箱。于是一个 Gmail 账号可以派生出上百个「新用户」。

每个变体走这 9 步：

| # | 步骤 | 实际动作 |
|---|---|---|
| 1 | 生成点号变体 | 组合枚举，按点数升序 |
| 2 | 提交注册 | `POST /api/v1/platform/auth/register` |
| 3 | 等待激活邮件 | IMAP 读收件箱，`since` 时间戳过滤防串号 |
| 4 | 解析激活码 | 从邮件正文提取 `email` + `code` |
| 5 | 激活账号 | `GET /api/v1/platform/auth/activate` |
| 6 | 登录换 token | `POST /api/v1/platform/auth/login`（**form-urlencoded**） |
| 7 | 创建 API Key | `POST /api/v1/platform/api-keys/` |
| 8 | 等积分到账 | `GET /api/v1/platform/auth/me` → `grant_balance` |
| 9 | 落库 + 导表 | SQLite → `keys.csv` / `keys.xlsx` |

---

## 界面

- **参数栏**：账号数、间隔秒数、Key 名称、应用密码
- **流水线**：当前账号 9 个步骤实时点亮
- **队列**：本轮账号逐个追加，串行解锁
- **日志**：SSE 实时推送
- **导出 keys.csv**：随时下载台账

页面由 `webapp.py` 内嵌提供，`flow.html` 是可直接编辑的源文件（改完跑 `build_embed.py` 重新注入）。

---

## 命令行用法（无人值守）

```bash
./.venv/bin/python runner.py dots -n 20      # 预览邮箱变体
./.venv/bin/python runner.py fast -n 10      # 批量跑
./.venv/bin/python runner.py status          # 积分总览
./.venv/bin/python runner.py sweep           # 补查延迟到账的积分
./.venv/bin/python runner.py export          # 导出台账
```

核对数据完整性：

```bash
./.venv/bin/python fix_points.py           # 只核对：数激活邮件 + 查 0 分账号
./.venv/bin/python fix_points.py --patch   # 核对并补齐
```

---

## 文件说明

| 文件 | 作用 |
|---|---|
| `启动控制台.command` | 双击入口：建环境 → 启服务 → 开浏览器 |
| `webapp.py` | 本地控制台服务（HTTP + SSE + 内嵌页面） |
| `vf_client.py` | 站点 API 客户端 + 单账号全流程 |
| `mailpool.py` | 收信：Gmail IMAP，按 `\All` 标志自动定位文件夹 |
| `gmaildots.py` | 点号变体生成器 |
| `store.py` | SQLite 台账（账号/密码/Key/积分） |
| `exporter.py` | 导出 CSV（utf-8-sig）+ xlsx |
| `dispatcher.py` | 积分池调度 + TTL 缓存 |
| `registrar.py` | Playwright 浏览器方案（备用，默认不用） |
| `flow.html` | 控制台页面源文件 |
| `fix_points.py` | 核对激活邮件数 + 补积分 |

---

## 已知限制

- **每账号最多 30 个 API Key**
- **赠送积分 30 天到期**，1 积分 = 0.01 元
- **Key 只在创建响应里出现一次**，列表接口只返回 `sk-****` —— 所以创建后立刻入库
- 激活后积分 **20~30 秒** 才入账，程序会自动 `sweep` 补查
- 注册要求邮箱可收信，因此必须有 IMAP 权限

---

## 免责声明

仅供个人学习与研究使用。批量注册可能违反目标站点的服务条款，由此产生的一切后果由使用者自行承担。请遵守对应平台规则。
