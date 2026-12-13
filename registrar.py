"""注册器：Playwright 全链路。

单账号流程：
  1. 取一个 Gmail 点号变体地址（如 zh.ang.san@gmail.com）
  2. 打开注册页 → 填邮箱/密码/同意条款 → 提交
  3. 轮询同一个 Gmail 收件箱，捞「本次注册之后到达」的验证邮件 → 打开激活链接
  4. 进入控制台 → 点「创建」→ 名称填「测试」→ 确认 → 截获新 API Key
  5. 顺手抓积分余额，整套落库

设计要点：
  * 共用收件箱必须靠 since 时间戳 + 已用链接去重，否则会拿到别的号的激活链接
  * Key 优先从创建接口的 JSON 响应截获；控制台 DOM 只作兜底
  * 每账号独立 context + 独立 profile 目录，避免指纹串联
"""
from __future__ import annotations

import asyncio
import os
import random
import re
import time
from typing import Any

from playwright.async_api import async_playwright

from mailpool import MailFactory, rand_token

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'languages', { get: () => ['zh-CN', 'zh', 'en'] });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 });
window.chrome = window.chrome || { runtime: {} };
"""


class Registrar:
    def __init__(self, cfg: dict[str, Any], store) -> None:
        self.cfg = cfg
        self.store = store
        self.target = cfg["target"]
        self.sel = self.target["selectors"]
        self.flow = self.target.get("api_key_flow", {})
        self.reg_cfg = cfg["register"]
        self.key_name = str(self.reg_cfg.get("key_name", "测试"))
        self.default_points = int(self.reg_cfg.get("default_points", 0))
        self.mail = MailFactory(cfg["mail"], used_emails=store.existing_emails())
        self._pw = None
        self._browser = None
        self._used_links: set[str] = set()      # 跨账号去重，防止复用别人的激活链接

    # ------------------------------------------------------------------ #
    def _mode(self) -> str:
        return str(self.reg_cfg.get("browser_mode", "launch")).lower()

    @property
    def is_cdp(self) -> bool:
        """True = 接管本机真实 Chrome（真实指纹/IP/登录态）；False = 自己启动 Chromium。"""
        return self._mode() == "cdp"

    async def start(self) -> None:
        self._pw = await async_playwright().start()
        if self.is_cdp:
            url = str(self.reg_cfg.get("cdp_url", "http://127.0.0.1:9222"))
            self._browser = await self._pw.chromium.connect_over_cdp(url)
            print(f"[浏览器] 已接管本机 Chrome：{url}  版本 {self._browser.version}")
            if not self._browser.contexts:
                print("[浏览器] 注意：接管到的是空 profile，隐蔽性等同自己启动")
            return

        proxy = self.reg_cfg.get("proxy") or None
        self._browser = await self._pw.chromium.launch(
            headless=bool(self.reg_cfg.get("headless", False)),
            proxy={"server": proxy} if proxy else None,
            args=["--disable-blink-features=AutomationControlled",
                  "--no-first-run", "--no-default-browser-check"],
        )

    async def stop(self) -> None:
        try:
            # CDP 模式下不能关浏览器 —— 那是用户自己的窗口
            if self._browser and not self.is_cdp:
                await self._browser.close()
        finally:
            if self._pw:
                await self._pw.stop()

    # ------------------------------------------------------------------ #
    async def register_one(self) -> dict[str, Any]:
        """跑完一个账号，返回 {ok, email, api_key, points, msg}。"""
        email_addr, mailbox = await self.mail.new()
        pwd = str(self.reg_cfg.get("password_template", "Fy!{rand12}")).format(
            rand12=rand_token(12)
        )
        acc_id = self.store.upsert_pending(email_addr, pwd)
        res = {"ok": False, "email": email_addr, "api_key": "", "points": 0, "msg": ""}
        try:
            token, api_key, points = await self._drive(email_addr, pwd, mailbox)
            self.store.mark_registered(email_addr, token=token, api_key=api_key,
                                       key_name=self.key_name, points=points)
            res.update(ok=True, api_key=api_key or "", points=points)
            return res
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"
            self.store.mark_status(acc_id, "failed", msg)
            res["msg"] = msg
            return res

    # ------------------------------------------------------------------ #
    async def _drive(self, email_addr: str, pwd: str, mailbox) -> tuple[str, str, int]:
        profile = os.path.join(self.reg_cfg.get("profile_dir", "./profiles"),
                               "p_" + rand_token(10))
        os.makedirs(profile, exist_ok=True)

        if self.is_cdp:
            # 直接复用用户真实 profile 的 context：真实 cookie / 指纹 / 登录态
            if self._browser.contexts:
                ctx = self._browser.contexts[0]
            else:
                ctx = await self._browser.new_context()
            page = await self._open_tab(ctx)
            owned_ctx = False
        else:
            ctx = await self._browser.new_context(
                user_agent=UA,
                viewport={"width": 1366, "height": 768},
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
            )
            await ctx.add_init_script(STEALTH_JS)
            page = await ctx.new_page()
            owned_ctx = True

        captured: dict[str, str] = {}
        tasks: list[asyncio.Task] = []
        page.on("response", lambda r: tasks.append(asyncio.create_task(self._grab(r, captured))))

        try:
            # ---------- 1. 注册 ----------
            await page.goto(self.target["register_url"], wait_until="domcontentloaded")
            await self._human(page)

            await self._fill(page, self.sel["email"], email_addr)
            await self._fill(page, self.sel["password"], pwd)
            await self._maybe_fill(page, self.sel.get("password2"), pwd)
            await self._maybe_check(page, self.sel.get("agree"))

            cap = await self._captcha(page)
            if cap is not None:
                await self._fill(page, self.sel["captcha_input"], cap)

            t_submit = time.time() - 5          # 留 5s 时钟漂移余量
            await page.click(self.sel["submit"], timeout=20000)
            await asyncio.sleep(2.5)
            await self._drain(tasks)

            # ---------- 2. 邮件激活 ----------
            hit = await mailbox.wait_verify(
                timeout=int(self.cfg["mail"].get("timeout", 180)),
                poll=int(self.cfg["mail"].get("poll_interval", 4)),
                since=t_submit,
                reject=self._used_links,
            )
            if not hit:
                raise RuntimeError("等验证邮件超时（查 Gmail 应用密码 / All Mail 是否可读 / 邮件是否被判垃圾）")
            if hit.url:
                self._used_links.add(hit.url)
                await page.goto(hit.url, wait_until="domcontentloaded")
                await asyncio.sleep(1.8)
                await self._drain(tasks)
            elif hit.code:
                box_sel = "input[name*='code'], input[id*='code'], input[placeholder*='验证码']"
                el = await page.query_selector(box_sel)
                if not el:
                    raise RuntimeError(f"邮件里只有验证码 {hit.code}，但页面上找不到输入框")
                await el.fill(hit.code)
                await page.keyboard.press("Enter")
                await asyncio.sleep(1.8)
                await self._drain(tasks)

            session_token = self._first_captured(captured)

            # ---------- 3. 建「测试」API Key ----------
            captured.clear()
            api_key = await self._create_api_key(page, email_addr, pwd, captured, tasks)
            if not api_key:
                raise RuntimeError("激活成功但没截到 API Key（核对 api_key_flow 选择器 / token_json_keys）")

            # ---------- 4. 积分 ----------
            points = await self._scrape_points(page) or self.default_points
            return session_token, api_key, points
        finally:
            for t in tasks:
                t.cancel()
            try:
                if owned_ctx:
                    await ctx.close()
                else:
                    # CDP 模式：只关标签页，先退出登录，避免下一个号继承上一个的会话
                    await self._logout(page)
                    await page.close()
            except Exception:
                pass

    async def _open_tab(self, ctx):
        """CDP 模式下优先新开标签页；某些环境（headless/沙箱）新建 target 会崩，退回已有页面。"""
        try:
            return await ctx.new_page()
        except Exception:
            if ctx.pages:
                return ctx.pages[0]
            raise

    async def _logout(self, page) -> None:
        url = self.target.get("logout_url")
        if not url:
            return
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=15000)
            await asyncio.sleep(0.8)
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    async def _create_api_key(self, page, email_addr: str, pwd: str,
                              captured: dict[str, str],
                              tasks: list[asyncio.Task]) -> str:
        flow = self.flow
        await page.goto(self.target["console_url"], wait_until="domcontentloaded")
        await asyncio.sleep(1.5)
        await self._drain(tasks)
        await self._ensure_login(page, email_addr, pwd)
        await self._drain(tasks)

        # 点「创建」
        btn = page.locator(flow["create_button"]).first
        await btn.wait_for(state="visible", timeout=20000)
        await btn.click()
        await asyncio.sleep(1.0)

        # 填名称「测试」
        name_sel = flow.get("name_input")
        if name_sel:
            el = await page.query_selector(name_sel)
            if el:
                await el.click()
                await el.fill("")
                await el.type(self.key_name, delay=random.randint(50, 120))

        # 确认
        confirm = flow.get("confirm") or flow["create_button"]
        await page.locator(confirm).last.click()
        await asyncio.sleep(2.0)
        await self._drain(tasks)

        key = self._first_captured(captured, prefix=self.target.get("key_prefix") or None)

        if not key:
            # DOM 兜底：弹窗里展示的明文 Key
            for s in [flow.get("key_cell", ""), "[data-testid='api-key']",
                      "code", ".key-value"]:
                if not s:
                    continue
                loc = page.locator(s).first
                try:
                    if await loc.count() and await loc.is_visible():
                        txt = (await loc.inner_text()).strip()
                        if len(txt) >= 16 and " " not in txt:
                            key = txt
                            break
                except Exception:
                    continue

        if not key:
            # 最后一招：整页扫一遍像 Key 的串
            body = await page.inner_text("body")
            m = re.search(r"\b([A-Za-z0-9_\-]{24,})\b", body)
            if m:
                key = m.group(1)
        return key or ""

    async def _ensure_login(self, page, email_addr: str, pwd: str) -> None:
        need = ("login" in page.url or "signin" in page.url
                or await page.query_selector(self.sel["password"]))
        if not need:
            return
        await page.goto(self.target["login_url"], wait_until="domcontentloaded")
        await self._human(page)
        await self._fill(page, self.sel["email"], email_addr)
        await self._fill(page, self.sel["password"], pwd)
        await page.click(self.sel["submit"], timeout=20000)
        await asyncio.sleep(2.5)
        await page.goto(self.target["console_url"], wait_until="domcontentloaded")
        await asyncio.sleep(1.5)

    async def _scrape_points(self, page) -> int:
        sel = self.sel.get("points")
        if not sel:
            return 0
        try:
            el = await page.query_selector(sel)
            if not el:
                return 0
            txt = (await el.inner_text()).strip()
            m = re.search(r"([\d,]+)", txt)
            return int(m.group(1).replace(",", "")) if m else 0
        except Exception:
            return 0

    # ------------------------------------------------------------------ #
    async def _captcha(self, page) -> str | None:
        mode = self.reg_cfg.get("captcha", "none")
        if mode == "none":
            return None
        if not await page.query_selector(self.sel.get("captcha_img", "img.captcha")):
            return None
        if mode == "manual":
            print("  [人工] 需要输图形验证码，请在浏览器里填好后回车：")
            return (await asyncio.to_thread(input, "  captcha> ")).strip()
        raise RuntimeError(f"captcha 模式 {mode} 未实现")

    async def _grab(self, resp, captured: dict[str, str]) -> None:
        if resp.status >= 400:
            return
        ct = (resp.headers or {}).get("content-type", "")
        if "json" not in ct:
            return
        try:
            data = await resp.json()
        except Exception:
            return
        keys = [k.lower() for k in self.target.get("token_json_keys", [])]

        def walk(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if k.lower() in keys and isinstance(v, str) and len(v) >= 12:
                        captured.setdefault(k, v)
                    walk(v)
            elif isinstance(o, list):
                for x in o:
                    walk(x)

        walk(data)

    def _first_captured(self, captured: dict[str, str],
                        prefix: str | None = None) -> str:
        """按 token_json_keys 的顺序挑；给了 prefix 就优先挑符合前缀的。"""
        order = [k.lower() for k in self.target.get("token_json_keys", [])]
        items = sorted(captured.items(),
                       key=lambda kv: order.index(kv[0].lower())
                       if kv[0].lower() in order else len(order))
        if prefix:
            for _, v in items:
                if v.startswith(prefix):
                    return v
        return items[0][1] if items else ""

    @staticmethod
    async def _drain(tasks: list[asyncio.Task]) -> None:
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
            tasks.clear()

    # ------------------------------------------------------------------ #
    async def _human(self, page) -> None:
        await page.mouse.move(random.randint(200, 900), random.randint(150, 600))
        await asyncio.sleep(random.uniform(0.4, 1.1))
        await page.mouse.wheel(0, random.randint(80, 260))
        await asyncio.sleep(random.uniform(0.3, 0.8))

    @staticmethod
    async def _fill(page, selector: str, value: str) -> None:
        el = await page.wait_for_selector(selector, timeout=25000)
        await el.click()
        await el.type(value, delay=random.randint(40, 110))

    @staticmethod
    async def _maybe_fill(page, selector: str | None, value: str) -> None:
        if not selector:
            return
        el = await page.query_selector(selector)
        if el:
            await el.click()
            await el.type(value, delay=random.randint(40, 110))

    @staticmethod
    async def _maybe_check(page, selector: str | None) -> None:
        if not selector:
            return
        el = await page.query_selector(selector)
        if el:
            try:
                await el.check()
            except Exception:
                await el.click()


# --------------------------------------------------------------------------- #
async def run_batch(cfg: dict[str, Any], store, count: int | None = None) -> list[dict]:
    n = count or int(cfg["register"].get("count", 1))
    delay = cfg["register"].get("delay_range", [30, 90])
    r = Registrar(cfg, store)
    await r.start()
    results: list[dict] = []
    ok = 0
    try:
        for i in range(1, n + 1):
            res = await r.register_one()
            results.append(res)
            ok += int(res["ok"])
            flag = "OK  " if res["ok"] else "FAIL"
            print(f"[{i}/{n}] {flag} {res['email']:<34} "
                  f"key={res['api_key'][:14] + '…' if res['api_key'] else '-'} "
                  f"points={res['points']}"
                  + ("" if res["ok"] else f"\n        ↳ {res['msg'][:180]}"))
            if i < n:
                w = random.uniform(float(delay[0]), float(delay[1]))
                print(f"        间隔 {w:.0f}s …")
                await asyncio.sleep(w)
    finally:
        await r.stop()
    print(f"\n本轮：成功 {ok} / {n}")
    return results
