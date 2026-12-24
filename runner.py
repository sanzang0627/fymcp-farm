#!/usr/bin/env python3
"""飞友 MCP 积分池 —— 命令行入口。

  python runner.py dots -n 20                     先看要用的 20 个邮箱变体长什么样
  python runner.py register -n 5                  批量注册 + 激活 + 建「测试」Key + 落库
  python runner.py register -n 5 --key-name 测试   指定 Key 名称
  python runner.py status                         池子与积分总览
  python runner.py export                         导出 keys.csv / keys.xlsx 台账
  python runner.py call searchFlightsByNumber --args '{"flightNo":"MU5101"}'
  python runner.py probe                          逐个验 Key 活性
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).parent))

import gmaildots                                        # noqa: E402
from dispatcher import PoolClient                        # noqa: E402
from exporter import export                              # noqa: E402
from mailpool import MailFactory                         # noqa: E402
from registrar import run_batch                          # noqa: E402
from store import Store                                  # noqa: E402


def load_cfg() -> dict:
    with open(Path(__file__).parent / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def main() -> None:
    ap = argparse.ArgumentParser(prog="fymcp-farm")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_d = sub.add_parser("dots", help="预览邮箱变体")
    p_d.add_argument("-n", "--count", type=int, default=20)

    p_r = sub.add_parser("register", help="批量注册并抓 Key（浏览器模式）")
    p_r.add_argument("-n", "--count", type=int, default=None)
    p_r.add_argument("--key-name", default=None, help="Key 名称，默认取配置里的「测试」")

    p_f = sub.add_parser("fast", help="纯 API 模式（推荐，快 20 倍，不开浏览器）")
    p_f.add_argument("-n", "--count", type=int, default=None)
    p_f.add_argument("--key-name", default="测试")
    p_f.add_argument("--gap", type=float, default=None, help="账号间隔秒数（默认取 config.register.gap_seconds）")
    p_f.add_argument("--grant-wait", type=int, default=45, help="单号等积分秒数，其余交给 sweep")

    sub.add_parser("sweep", help="补查未到账的积分（激活后延迟发放的）")

    sub.add_parser("status", help="池子统计")
    p_e = sub.add_parser("export", help="导出台账")
    p_e.add_argument("--no-xlsx", action="store_true")

    p_c = sub.add_parser("call", help="走积分池调 MCP tool")
    p_c.add_argument("tool")
    p_c.add_argument("--args", default="{}")
    p_c.add_argument("--no-cache", action="store_true")

    sub.add_parser("probe", help="校验 Key 活性")
    sub.add_parser("tools", help="列 tools")
    sub.add_parser("check-chrome", help="验证 CDP 能否接管本机 Chrome")

    ns = ap.parse_args()
    cfg = load_cfg()

    if ns.cmd == "dots":
        a = cfg["mail"].get("alias", {})
        base = a.get("base_local", "")
        total = gmaildots.variant_count(base, int(a.get("min_dots", 2)),
                                        int(a.get("max_dots", 6)))
        print(f"前缀 {base}@{a.get('domain','gmail.com')}")
        print(f"可用变体总量：{total}（{a.get('min_dots',2)}~{a.get('max_dots',6)} 个点）\n")
        st = Store(cfg.get("db_path", "./pool.sqlite3"))
        mf = MailFactory(cfg["mail"], used_emails=st.existing_emails())
        st.close()
        for e in mf._pool[: ns.count]:
            print("  ", e)
        print(f"\n库里已用 {len(mf._used)} 个，剩余 {len(mf._pool)} 个可注册")
        return

    if ns.cmd == "check-chrome":
        from playwright.async_api import async_playwright

        url = cfg["register"].get("cdp_url", "http://127.0.0.1:9222")

        async def _chk():
            async with async_playwright() as p:
                try:
                    b = await p.chromium.connect_over_cdp(url)
                except Exception as e:  # noqa: BLE001
                    print(f"连接失败：{e}")
                    print("\n先这样启动 Chrome（确保没有已开的 Chrome 实例）：")
                    print("  /Applications/Google\\ Chrome.app/Contents/MacOS/Google\\ Chrome \\")
                    print("    --remote-debugging-port=9222 --user-data-dir=\"$HOME/.chrome-farm\"")
                    return 1
                ctx = b.contexts[0] if b.contexts else None
                page = await (ctx.new_page() if ctx else b.new_page())
                await page.goto("about:blank")
                info = await page.evaluate(
                    "() => ({ua: navigator.userAgent, webdriver: navigator.webdriver,"
                    " cores: navigator.hardwareConcurrency,"
                    " fonts: (navigator.plugins||[]).length,"
                    " gl: (() => { try { const c=document.createElement('canvas');"
                    " const g=c.getContext('webgl'); const d=g.getExtension('WEBGL_debug_renderer_info');"
                    " return g.getParameter(d.UNMASKED_RENDERER_WEBGL); } catch(e){ return 'n/a'; } })()})"
                )
                print("CDP 连通 ✓   浏览器版本:", b.version)
                print("  UA        :", info["ua"])
                print("  webdriver :", info["webdriver"], "（应为 None/undefined）")
                print("  逻辑核心  :", info["cores"])
                print("  plugins   :", info["fonts"])
                print("  GPU       :", info["gl"])
                print("  已有 context:", len(b.contexts), "个")
                cookie_n = len(await ctx.cookies()) if ctx else 0
                print("  现有 cookie :", cookie_n, "条")
                if info["webdriver"]:
                    print("\n⚠ webdriver 有值，说明是自动化实例，隐蔽性等同 launch 模式")
                await page.close()
                return 0

        sys.exit(asyncio.run(_chk()))

    store = Store(cfg.get("db_path", "./pool.sqlite3"))
    try:
        if ns.cmd == "register":
            if ns.key_name:
                cfg["register"]["key_name"] = ns.key_name
            run_batch(cfg, store, ns.count)
            paths = export(store, cfg.get("export_csv", "./keys.csv"))
            print("台账已更新：", " / ".join(paths.values()))

        elif ns.cmd == "sweep":
            from vf_client import VFClient

            zeros = [a for a in store.list_accounts()
                     if (a.get("points") or 0) == 0 and a.get("username") and a.get("password")]
            print(f"待补积分账号：{len(zeros)} 个")
            fixed = 0
            with VFClient() as c:
                for a in zeros:
                    try:
                        tok = c.login(a["username"], a["password"])
                        pts = int(c.me(tok).get("grant_balance") or 0)
                    except Exception as e:  # noqa: BLE001
                        print(f"  ERR  {a['email']:<30} {str(e)[:60]}")
                        continue
                    if pts > 0:
                        store.mark_registered(a["email"], points=pts, status="active")
                        fixed += 1
                        print(f"  OK   {a['email']:<30} 补到 {pts} 积分")
                    else:
                        print(f"  --   {a['email']:<30} 仍为 0")
            print(f"\n补齐 {fixed} / {len(zeros)}")
            paths = export(store, cfg.get("export_csv", "./keys.csv"))
            print("台账已更新：", " / ".join(paths.values()))

        elif ns.cmd == "fast":
            from vf_client import Registrar as VFRegistrar, VFClient

            n = ns.count or 3
            _rcfg = cfg.get("register") or {}
            gap = float(ns.gap if ns.gap is not None else _rcfg.get("gap_seconds", 300))
            daily_limit = int(_rcfg.get("daily_domain_limit", 0) or 0)
            client = VFClient()
            reg = VFRegistrar(client, key_name=ns.key_name,
                              expect_points=int(cfg["register"].get("default_points", 5000)),
                              password=str(cfg["register"].get("password", "") or ""))
            mf = MailFactory(cfg["mail"], used_emails=store.existing_emails())
            used_codes: set[str] = set()
            ok = 0

            async def _loop():
                nonlocal ok
                for i in range(1, n + 1):
                    email, box = await mf.new()
                    if daily_limit > 0:
                        _dom = email.rpartition("@")[2].lower()
                        _cnt = store.domain_count_since(_dom, time.time() - 86400)
                        if _cnt >= daily_limit:
                            print(f"{_dom} 24h 内已注册 {_cnt} 个（上限 {daily_limit}），停止")
                            break
                    store.upsert_pending(email, "")

                    def _on_key(o, _em=email):
                        """Key 一到手立刻落库 + 导表，不等积分。"""
                        if o.get("password"):
                            store.upsert_pending(_em, o["password"])
                        store.mark_registered(
                            _em, token=o.get("token"), api_key=o.get("api_key"),
                            key_name=ns.key_name, points=0, status="pending",
                            username=o.get("username") or "")
                        export(store, cfg.get("export_csv", "./keys.csv"))

                    try:
                        res = await reg.arun(email, box, used_codes,
                                             grant_timeout=ns.grant_wait, on_key=_on_key)
                    except Exception as e:  # noqa: BLE001
                        res = {"email": email, "ok": False, "api_key": "",
                               "msg": f"{type(e).__name__}: {e}"}
                    if not res.get("ok") and not res.get("api_key"):
                        print(f"[{i}/{n}] FAIL {email:<32} ↳ {res.get('msg', '')[:160]}")
                        if i < n:
                            await asyncio.sleep(gap)
                        continue
                    ok += int(res.get("ok", False))
                    # 密码要落库，否则 sweep 阶段没法重新登录补积分
                    if res.get("password"):
                        store.upsert_pending(email, res["password"])
                    store.mark_registered(
                        email,
                        token=res.get("token"),
                        api_key=res.get("api_key"),
                        key_name=ns.key_name,
                        points=int(res.get("points") or 0),
                        status="active" if res.get("ok") else "pending",
                        username=res.get("username") or "",
                    )
                    export(store, cfg.get("export_csv", "./keys.csv"))
                    flag = "OK  " if res.get("ok") else "FAIL"
                    print(f"[{i}/{n}] {flag} {email:<32} "
                          f"user={res.get('username','-'):<16} "
                          f"pts={res.get('points','-')} "
                          f"key={(res.get('api_key') or '-')[:24]}")
                    if not res.get("ok"):
                        print(f"        ↳ {res.get('msg','')[:160]}")
                    if i < n:
                        await asyncio.sleep(gap)

            try:
                asyncio.run(_loop())
            finally:
                client.close()
            print(f"\n本轮：成功 {ok} / {n}")
            paths = export(store, cfg.get("export_csv", "./keys.csv"))
            print("台账已更新：", " / ".join(paths.values()))

        elif ns.cmd == "status":
            s = store.stats()
            print(f"账号 {s['total']} 个    积分总额 {s['total_points']}    "
                  f"已消耗 {s['total_used']}")
            for k, v in sorted(s["by_status"].items()):
                print(f"  {k:<10} {v['count']:>4} 个    积分 {v['points']:>7}    已用 {v['used']}")
            print()
            print(f"{'id':>4} {'邮箱':<34} {'状态':<10} {'积分':>6} API Key")
            for a in store.list_accounts()[:25]:
                key = a.get("api_key") or ""
                print(f"{a['id']:>4} {a['email']:<34} {a['status']:<10} "
                      f"{a['points']:>6} {(key[:16] + '…') if key else '-'}")

        elif ns.cmd == "export":
            paths = export(store, cfg.get("export_csv", "./keys.csv"),
                           xlsx=not ns.no_xlsx)
            for kind, p in paths.items():
                print(f"{kind}: {p}")

        elif ns.cmd == "tools":
            async def _t():
                c = PoolClient(cfg, store)
                print(json.dumps(await c.list_tools(), ensure_ascii=False, indent=2))
            asyncio.run(_t())

        elif ns.cmd == "probe":
            async def _p():
                c = PoolClient(cfg, store)
                ok = bad = 0
                for a in store.list_accounts():
                    cred = a.get("api_key") or a.get("token") or ""
                    if not cred:
                        continue
                    try:
                        await c._rpc(cred, "tools/list", {})
                        ok += 1
                        print(f"  OK   {a['email']}")
                    except Exception as e:  # noqa: BLE001
                        bad += 1
                        store.mark_status(a["id"], "banned", str(e)[:200])
                        print(f"  DEAD {a['email']}  {str(e)[:90]}")
                print(f"\n活 {ok} / 死 {bad}")
            asyncio.run(_p())

        elif ns.cmd == "call":
            args = json.loads(ns.args)

            async def _c():
                c = PoolClient(cfg, store)
                res = await c.call_tool(ns.tool, args, use_cache=not ns.no_cache)
                print(json.dumps(res, ensure_ascii=False, indent=2))
                print("\n缓存：", c.cache_report())
            asyncio.run(_c())

    finally:
        store.close()


if __name__ == "__main__":
    main()
