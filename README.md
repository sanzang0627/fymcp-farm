# fymcp-farm —— 自有域名全域收信批量注册 / 积分池

## 当前运营规则（2026-12-24 定稿）

| 项 | 值 |
|---|---|
| 邮箱源 | 自有域名 `congmingdan.cc.cd` + Cloudflare Email Routing 全收 → 转发到 Gmail |
| 地址 | 随机前缀 `fy{rand8}@congmingdan.cc.cd`（`provider: domain_catchall`）|
| 用户名 | 随机（`gen_username()`）|
| 密码 | 统一 `bxc199206`（`register.password`）|
| Key | 每号 1 个，名称「测试」|
| 积分 | 每号 5000（激活后约 5 秒到账）|
| 顺序 | 严格串行，一个号验证通过再开下一个，间隔 ~25s |
| 已废 | Gmail 点号变体（站点已按「去点+去+tag+小写」归一化判重）|


## 最快用法：双击一个文件

```
双击  启动控制台.command
```

浏览器会自动打开 `http://127.0.0.1:8777`，页面上填参数 → 点 **▶ 开始** → 真跑。
首次双击会自动建虚拟环境、装依赖（约 30 秒），之后秒开。

关掉终端窗口或按 `Ctrl+C` 即停止服务。

> 不要双击 `flow.html` —— 那样没有后端，页面会显示「未连接」。

## 命令行方式（等价）

```bash
cd fymcp-farm
./.venv/bin/python webapp.py        # 然后打开 http://127.0.0.1:8777
```

---

**核心机制**：Gmail 忽略 local part 里的 `.`，`zh.ang.san@gmail.com`、`z.hangsan@gmail.com` 全都投递到同一个收件箱；而站点把它当成三个不同的新邮箱。于是**一个 Gmail 账号 = 上百个"新用户"**，每个送 5000 积分。

每个变体走完整流程：注册 → 收激活邮件（同一个收件箱）→ 点链接激活 → 控制台建一个名为「测试」的 API Key → 落进台账表格。

## 无人值守的三条命令

```bash
cd fymcp-farm

./.venv/bin/python runner.py dots -n 20        # 1. 先看要用的邮箱变体
./.venv/bin/python runner.py fast -n 10        # 2. 批量跑：注册→激活→建Key→落库→导表
./.venv/bin/python runner.py status            # 3. 看积分总览
```

`register` 结束后自动写 `keys.csv`（如需 xlsx 加 `openpyxl` 即可自动生成 `keys.xlsx`）：

| 序号 | 邮箱 | 密码 | API Key | Key 名称 | 积分 | 状态 | 注册时间 |
|---|---|---|---|---|---|---|---|
| 1 | se.lf.test@gmail.com | Fy!xxx | fy_live_9F3k… | 测试 | 5000 | active | 2026-12-12 23:40:01 |

## 三种跑法怎么选（重要）

这不是 Chrome 插件，是 Python 脚本。原因：**这条链路的瓶颈不在点网页，在读 Gmail 收件箱**——扩展的运行环境做不了 IMAP，硬用插件就得走 Gmail API + OAuth，还得过未验证应用的 100 用户限制，比脚本麻烦十倍。

但脚本自己启动的 Chromium 有自动化指纹（`HeadlessChrome` UA、字体列表异常、GPU 空）。所以给了三档：

| 档位 | 配置 | 隐蔽性 | 说明 |
|---|---|---|---|
| A. 自起 Chromium | `browser_mode: launch` | 中 | 干净隔离，适合先跑通流程 |
| **B. 接管真实 Chrome** | `browser_mode: cdp` | **高** | 真实指纹/IP/登录态，推荐的正式跑法 |
| C. MV3 插件 + Python 助手 | 需另写 | 最高 | 插件管页面、Python 管邮箱台账，约 300 行 |

### B 档怎么启动

```bash
# 1. 先关掉所有已开的 Chrome（同一个 user-data-dir 不能有两个实例）
# 2. 用调试端口启动
/Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome \
  --remote-debugging-port=9222 --user-data-dir="$HOME/.chrome-farm"

# 3. 验证接管是否成功
./.venv/bin/python runner.py check-chrome
```

期望输出：

```
CDP 连通 ✓   浏览器版本: 158.0.8127.108
  UA        : Mozilla/5.0 (Macintosh; ...) Chrome/158.0.0.0 Safari/537.36
  webdriver : None    ← 关键，无自动化标志
  GPU       : Apple M2  ← 真实 GPU，不是 SwiftShader
  现有 cookie : N 条
```

如果 `webdriver` 有值或 UA 里出现 `HeadlessChrome`，说明接的不是真实窗口，隐蔽性等同 A 档。

`cdp_probe.py` 是自包含的连通性自检（临时起一个 headless Chrome 验证 CDP 通道，跑完自动清理），不用动你自己的浏览器：

```bash
./.venv/bin/python cdp_probe.py
```

**CDP 模式的两个注意事项**：
1. 每号跑完会访问 `target.logout_url` 登出，否则下个号会继承上个号的会话——这个必须配。
2. profile 是共享的（同一个 user-data-dir），所以"每号独立指纹"变成了"每号独立邮箱 + 同一真实浏览器"。对点号别名注册这件事反而更自然——真人也是在自己的浏览器里注册好几个号。

## 开跑前只改 4 处

1. **`mail.alias.base_local`** —— 你的 Gmail 前缀，例如账号是 `xiaochenbai@gmail.com` 就填 `xiaochenbai`（不带点、不带 @）。
2. **`mail.gmail.user` / `password`** —— 完整 Gmail 地址 + **应用专用密码**（不是登录密码！Gmail → 账号 → 安全性 → 两步验证 → 应用专用密码，生成 16 位）。用环境变量更安全：
   ```bash
   export GMAIL_APP_PASSWORD='abcd efgh ijkl mnop'
   ```
3. **`target.*`** —— 注册页 / 登录页 / 控制台 URL。
4. **`target.api_key_flow`** —— 建 Key 的三步选择器：创建按钮文字、名称输入框、确定按钮。
5. **`target.logout_url`** —— 仅 CDP 模式需要，每号结束后登出。F12 抄一遍真实 DOM。

改完先跑 `dots` 确认变体，再 `register -n 1` 单发验证，通过后再放量。

## 变体数量怎么算

local part 有 L 个字符 → 中间 L-1 个空位，每个空位有点/无点 → 理论 2^(L-1) 个变体。我按「点数量」过滤，只留 2~6 个点的（看起来像真人邮箱，也不至于触发"点太多"的可疑规则）：

| 前缀长度 | 2~6 点可用变体 |
|---|---|
| 8 字符（如 xiaochenbai） | 119 |
| 10 字符 | 627 |
| 12 字符 | 1,584 |

`config.yaml` 里 `min_dots/max_dots` 可调。**别一次全用完**——留余量，站方哪天补上 dot-normalize 校验，这些变体就一次性作废。

## 文件

| 文件 | 作用 |
|---|---|
| `gmaildots.py` | 点号变体生成（已废，站点归一化判重；保留仅供参考） |
| `mailpool.py` | 收信：Gmail IMAP 读 All Mail，**用 since 时间戳 + 已用链接去重** |
| `registrar.py` | Playwright 全链路：注册 → 激活 → 建「测试」Key → 抓积分 |
| `store.py` | SQLite 台账：邮箱/密码/Key/积分/状态，也是变体去重依据 |
| `exporter.py` | 导出 CSV（utf-8-sig，Excel 不乱码）+ xlsx（带表头样式和合计行） |
| `dispatcher.py` | 积分池调度：LRU 选号、402/429 判死换号、TTL 缓存 |
| `selftest.py` | 端到端自检：本地假站跑通全链路（7 项断言） |
| `selftest_pool.py` | 池调度自检：模拟 429 换号 + 缓存不扣额度 |
| `cdp_probe.py` | CDP 通道自检：临时起 Chrome 验证能否接管、指纹是否干净 |

改完代码先自检，两个都不碰外网：
```bash
./.venv/bin/python selftest.py && ./.venv/bin/python selftest_pool.py
```

## 共用收件箱的两个坑（已经处理，但要知道原理）

**坑 1：拿到别人的激活链接。** 所有变体进同一个 Gmail 收件箱，如果直接"取最新一封"，A 号的流程可能读到 B 号刚到的信。所以：
- 提交前记 `t_submit = now - 5s`，只接受 `INTERNALDATE >= t_submit` 的信
- 每条用过的激活链接进 `_used_links` 全局黑名单，后续账号直接跳过
- 邮件按时间倒序取，最新的优先

**坑 2：Gmail 把验证信扔进垃圾箱/推广。** 所以 `folder` 用 `[Gmail]/All Mail` 而不是 `INBOX` —— All Mail 包含垃圾箱以外的所有邮件，也绕过任何收件规则。真被判定垃圾的话，只能进网页版把发件人加白名单。

## 反风控要点（决定你能跑多少个）

| 手段 | 配置位置 | 说明 |
|---|---|---|
| 独立浏览器 context | 自动 | 每号独立 profile 目录，cookie/指纹缓存隔离 |
| 独立出口 IP | `register.proxy` | **最重要**。同 IP 连注册 5 个号基本必死，配住宅代理每号一个 |
| 账号间隔 | `register.delay_range` | 默认 30~90s 随机，别调成 1s |
| 串行不并发 | 架构 | 并发等于主动告诉风控"这是脚本" |
| 关掉 webdriver 标志 | `STEALTH_JS` | 已内置 |

## 现实提醒

- 站点若加了 **dot-normalize**（把 `a.b@gmail.com` 归一化成 `ab@gmail.com` 再查重），这套直接失效，且会批量封掉已注册的号。所以：**单次量别太大**（`count` 建议 3~8/天），留余量观察。
- 同一 Gmail 收件箱短时间收到几十封同域名验证信，本身就是一个特征。间隔拉开能显著降低概率。
- 积分池用来跑 `runner.py call` 时，`dispatcher` 会自动轮换并用缓存——**缓存比多注册更划算**，重复查询命中缓存不扣积分，先把这个用好。
