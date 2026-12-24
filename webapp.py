#!/usr/bin/env python3
"""本地控制台服务：把 flow.html 变成可点击操控的真实自动化。

启动：
    ./.venv/bin/python webapp.py          # http://127.0.0.1:8777
    ./.venv/bin/python webapp.py 9000     # 换端口

接口：
    GET  /              控制面板页面
    GET  /api/events    SSE 实时事件流（步骤 / 日志 / 统计）
    GET  /api/state     当前快照
    POST /api/start     {"count":3,"gap":20,"key_name":"测试","grant_wait":45,"mail_password":""}
    POST /api/stop      停止本轮
    GET  /api/export    下载 keys.csv

点「开始」→ 后台线程跑 asyncio 任务 → 逐步推事件 → 页面实时点亮流水线。
"""
from __future__ import annotations

import asyncio
import json
import os
import queue
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

from exporter import export                                # noqa: E402
from mailpool import MailFactory                            # noqa: E402
from store import Store                                     # noqa: E402
from vf_client import (AlreadyRegistered, EmailRejected, Registrar as VFRegistrar,
                       VFClient)     # noqa: E402

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8777
SECRET_FILE = HERE / ".gmail_pw"


def load_saved_pw() -> str:
    """本地保存的应用专用密码（权限 600），填一次以后就不用再输。"""
    try:
        if SECRET_FILE.exists():
            return SECRET_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        pass
    return ""


def save_pw(pw: str) -> None:
    if not pw:
        return
    try:
        SECRET_FILE.write_text(pw, encoding="utf-8")
        os.chmod(SECRET_FILE, 0o600)
    except Exception:
        pass


def resolve_pw() -> str:
    """优先级：本地保存 > 环境变量 GMAIL_APP_PASSWORD（去空格）。"""
    pw = load_saved_pw()
    if pw:
        return pw.replace(" ", "")
    env = os.environ.get("GMAIL_APP_PASSWORD", "")
    return env.replace(" ", "")


# --------------------------------------------------------------------------- #
class Bus:
    """worker 线程 → 任意多个 SSE 客户端，带最近事件回放。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: list[queue.Queue] = []
        self._recent: list[dict] = []

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=3000)
        with self._lock:
            self._subs.append(q)
            for ev in self._recent[-80:]:
                try:
                    q.put_nowait(ev)
                except queue.Full:
                    break
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def emit(self, ev: dict) -> None:
        ev = dict(ev)
        ev.setdefault("ts", time.strftime("%H:%M:%S"))
        with self._lock:
            self._recent.append(ev)
            if len(self._recent) > 500:
                self._recent = self._recent[-250:]
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(ev)
            except queue.Full:
                pass


BUS = Bus()
JOB_LOCK = threading.Lock()
JOB: dict = {"alive": False, "stop": False, "opts": {}, "done": 0, "total": 0}


def load_cfg() -> dict:
    with open(HERE / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def page_bytes() -> bytes:
    """优先读同目录 flow.html（方便改样式）；没有就用内嵌副本，保证单文件可跑。"""
    fp = HERE / "flow.html"
    if fp.exists():
        return fp.read_bytes()
    return PAGE.encode("utf-8")


def snapshot() -> dict:
    cfg = load_cfg()
    st = Store(cfg.get("db_path", "./pool.sqlite3"))
    try:
        s = st.stats()
        accs = st.list_accounts()
    finally:
        st.close()
    return {
        "running": JOB["alive"],
        "done": JOB["done"],
        "total": JOB["total"],
        "has_password": bool(resolve_pw()),
        "accounts": [
            {"email": a["email"], "points": a["points"] or 0,
             "key": a.get("api_key") or "", "user": a.get("username") or "",
             "status": a["status"]}
            for a in accs
        ],
        "stats": {
            "total": s["total"], "points": s["total_points"], "used": s["total_used"],
            "keys": sum(1 for a in accs if a.get("api_key")),
        },
    }


# --------------------------------------------------------------------------- #
async def _run_async(opts: dict) -> None:
    cfg = load_cfg()

    # 密码解析：本次提交 > 本地保存 > 环境变量。第一次填完就落盘，下次免输。
    submitted = str(opts.get("mail_password") or "").replace(" ", "").strip()
    if submitted:
        save_pw(submitted)
    pw = submitted or resolve_pw()

    if not pw:
        BUS.emit({"type": "log", "level": "r",
                  "text": "缺少 Gmail 应用专用密码：在上方「应用密码」框填 16 位密码点开始即可（只需填一次，之后自动记住）"})
        BUS.emit({"type": "run_end", "ok": False, "msg": "未配置邮箱密码"})
        return
    cfg["mail"]["gmail"]["password"] = pw

    count = int(opts.get("count") or 1)
    _rcfg = cfg.get("register") or {}
    _gap_in = opts.get("gap")
    gap = float(_gap_in if (_gap_in is not None and str(_gap_in) != "") else _rcfg.get("gap_seconds", 300))
    daily_limit = int(_rcfg.get("daily_domain_limit", 0) or 0)
    key_name = str(opts.get("key_name") or "测试")
    grant_wait = int(opts.get("grant_wait") or 45)

    store = Store(cfg.get("db_path", "./pool.sqlite3"))
    client = VFClient()
    JOB.update(done=0, total=count)

    BUS.emit({"type": "run_start", "total": count})
    BUS.emit({"type": "log", "level": "c",
              "text": f"开始本轮：{count} 个账号 · 间隔 {gap:.0f}s · Key 名称「{key_name}」· 串行"})

    done = pts = keys = 0
    try:
        mf = MailFactory(cfg["mail"], used_emails=store.existing_emails())
        reg = VFRegistrar(client, key_name=key_name,
                          password=str((cfg.get("register") or {}).get("password") or ""))
        used_codes: set[str] = set()

        for i in range(count):
            if JOB["stop"]:
                BUS.emit({"type": "log", "level": "a", "text": "已手动停止"})
                break

            res = None
            email = ""
            for attempt in range(4):
                if attempt:
                    await asyncio.sleep(3)      # 别连击，避免触发 429
                try:
                    email, box = await mf.new()
                except Exception as e:  # noqa: BLE001
                    BUS.emit({"type": "log", "level": "r", "text": f"     邮箱分配失败：{e}"})
                    break

                # 同域名 24h 上限：到量就停，别把域名再刷进黑名单
                if daily_limit > 0:
                    _dom = email.rpartition("@")[2].lower()
                    _cnt = store.domain_count_since(_dom, time.time() - 86400)
                    if _cnt >= daily_limit:
                        BUS.emit({"type": "log", "level": "a",
                                  "text": f"     {_dom} 24h 内已注册 {_cnt} 个（上限 {daily_limit}），本轮停止"})
                        JOB["stop"] = True
                        break

                BUS.emit({"type": "account_start", "index": i, "email": email})
                BUS.emit({"type": "step", "index": i, "step": "variant",
                          "state": "done", "out": email})
                BUS.emit({"type": "log", "level": "c",
                          "text": f"[{i + 1}/{count}] 地址 → {email}"})

                _last = {"step": "register"}

                def on_step(step, state, out="", _i=i):
                    _last["step"] = step
                    BUS.emit({"type": "step", "index": _i, "step": step,
                              "state": state, "out": out})
                    if state in ("done", "warn", "fail"):
                        lv = {"done": "g", "warn": "a", "fail": "r"}[state]
                        BUS.emit({"type": "log", "level": lv,
                                  "text": f"     {step:<9}{out}"})

                def on_key(o, _email=email):
                    """Key 建出来那一刻立刻落库 + 写表（不等积分轮询）。"""
                    if o.get("password"):
                        store.upsert_pending(_email, o["password"])
                    store.mark_registered(
                        _email,
                        token=o.get("token"),
                        api_key=o.get("api_key"),
                        key_name=key_name,
                        points=0,
                        status="pending",
                        username=o.get("username") or "",
                    )
                    try:
                        export(store, cfg.get("export_csv", "./keys.csv"))
                        BUS.emit({"type": "log", "level": "d",
                                  "text": "     已落表 → keys.csv / keys.xlsx"})
                    except Exception as e:  # noqa: BLE001
                        BUS.emit({"type": "log", "level": "a",
                                  "text": f"     落表失败：{e}"})

                try:
                    res = await reg.arun(email, box, used_codes,
                                         grant_timeout=grant_wait, on_step=on_step,
                                         on_key=on_key)
                except (AlreadyRegistered, EmailRejected) as e:
                    # 站点判重/拉黑：换下一个地址，不算失败账号
                    BUS.emit({"type": "step", "index": i, "step": "register",
                              "state": "fail", "out": str(e)[:60]})
                    BUS.emit({"type": "log", "level": "a",
                              "text": f"     ↷ {email} 不可用（{e}），换下一个地址"})
                    res = None
                    continue
                except Exception as e:  # noqa: BLE001
                    res = {"email": email, "ok": False, "api_key": "",
                           "msg": f"{type(e).__name__}: {e}"}
                    BUS.emit({"type": "step", "index": i, "step": _last["step"],
                              "state": "fail", "out": str(e)[:60]})
                    BUS.emit({"type": "log", "level": "r", "text": f"     ✗ {res['msg'][:180]}"})
                    _body = getattr(e, "body", None) or {}
                    if getattr(e, "status", 0) == 429 or _body.get("code") == 429:
                        BUS.emit({"type": "log", "level": "r",
                                  "text": "     被限流（429），本轮停止，过一会儿再跑"})
                        JOB["stop"] = True
                break

            if res is None:
                BUS.emit({"type": "log", "level": "a", "text": "     没有可用地址，跳过该号"})
                break

            if not res.get("ok") and not res.get("api_key"):
                # 失败号不计入完成数，也不写台账（避免 done 虚增）
                BUS.emit({"type": "log", "level": "r",
                          "text": f"     该号未成功，不计入完成：{(res.get('msg') or '')[:120]}"})
                break

            if res.get("password"):
                store.upsert_pending(email, res["password"])
            # 没真正激活（is_active=false）的号记账为 pending，别标成 active
            _act = res.get("is_active")
            _status = "active" if (res.get("ok") and _act is not False) else "pending"
            store.mark_registered(
                email,
                token=res.get("token"),
                api_key=res.get("api_key"),
                key_name=key_name,
                points=int(res.get("points") or 0),
                status=_status,
                username=res.get("username") or "",
            )
            BUS.emit({"type": "step", "index": i, "step": "save",
                      "state": "done", "out": "已入库"})

            done += 1
            pts += int(res.get("points") or 0)
            keys += 1 if res.get("api_key") else 0
            JOB["done"] = done
            BUS.emit({"type": "account_done", "index": i, "email": email,
                      "points": int(res.get("points") or 0),
                      "key": res.get("api_key") or "",
                      "user": res.get("username") or "",
                      "ok": bool(res.get("ok"))})
            BUS.emit({"type": "stats", **snapshot()["stats"]})

            # 每完成一个号立刻写台账（keys.csv / keys.xlsx），不等整轮结束
            try:
                export(store, cfg.get("export_csv", "./keys.csv"))
                BUS.emit({"type": "log", "level": "d",
                          "text": f"     台账已更新 → keys.csv / keys.xlsx"})
            except Exception as e:  # noqa: BLE001
                BUS.emit({"type": "log", "level": "a",
                          "text": f"     台账导出失败：{e}"})

            if i < count - 1 and not JOB["stop"]:
                BUS.emit({"type": "log", "level": "d",
                          "text": f"     间隔 {gap:.0f}s 后开始下一个…"})
                for _ in range(int(gap)):
                    if JOB["stop"]:
                        break
                    await asyncio.sleep(1)

        zeros = [a for a in store.list_accounts()
                 if (a.get("points") or 0) == 0 and a.get("username") and a.get("password")]
        if zeros:
            BUS.emit({"type": "log", "level": "c",
                      "text": f"sweep：补查 {len(zeros)} 个未到账账号"})
            for a in zeros:
                try:
                    tok = client.login(a["username"], a["password"])
                    p = int(client.me(tok).get("grant_balance") or 0)
                except Exception:
                    continue
                if p > 0:
                    store.mark_registered(a["email"], points=p, status="active")
                    pts += p
                    BUS.emit({"type": "log", "level": "g",
                              "text": f"     补到 {p} 积分 ← {a['email']}"})
                    BUS.emit({"type": "point_fix", "email": a["email"], "points": p})
                    BUS.emit({"type": "stats", **snapshot()["stats"]})
                    try:
                        export(store, cfg.get("export_csv", "./keys.csv"))
                    except Exception:  # noqa: BLE001
                        pass

        paths = export(store, cfg.get("export_csv", "./keys.csv"))
        BUS.emit({"type": "log", "level": "g",
                  "text": f"台账已导出：{', '.join(paths.values())}"})
        BUS.emit({"type": "run_end", "ok": True, "done": done, "points": pts, "keys": keys})
        BUS.emit({"type": "log", "level": "c",
                  "text": f"═══ 本轮结束：{done} 个账号 · {pts} 积分 · {keys} 个 Key ═══"})
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        BUS.emit({"type": "log", "level": "r", "text": f"任务异常：{e}"})
        BUS.emit({"type": "run_end", "ok": False, "msg": str(e)[:200]})
    finally:
        client.close()
        store.close()
        with JOB_LOCK:
            JOB["alive"] = False
            JOB["stop"] = False


def _worker(opts: dict) -> None:
    try:
        asyncio.run(_run_async(opts))
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        with JOB_LOCK:
            JOB["alive"] = False


# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _raw(self, data: bytes, ctype: str, dl: str | None = None):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if dl:
            self.send_header("Content-Disposition", f'attachment; filename="{dl}"')
        self.end_headers()
        self.wfile.write(data)

    def _file(self, path: Path, ctype: str, dl: str | None = None):
        self._raw(path.read_bytes(), ctype, dl)

    def do_GET(self):  # noqa: N802
        p = self.path.split("?")[0]

        if p in ("/", "/index.html", "/flow.html"):
            self._raw(page_bytes(), "text/html; charset=utf-8")
            return

        if p == "/api/state":
            self._json(snapshot())
            return

        if p == "/api/export":
            cfg = load_cfg()
            fp = HERE / Path(cfg.get("export_csv", "./keys.csv")).name
            if not fp.exists():
                st = Store(cfg.get("db_path", "./pool.sqlite3"))
                try:
                    export(st, cfg.get("export_csv", "./keys.csv"))
                finally:
                    st.close()
            self._file(fp, "text/csv; charset=utf-8", "keys.csv")
            return

        if p == "/api/events":
            self._sse()
            return

        self._json({"error": "not found"}, 404)

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        q = BUS.subscribe()
        try:
            self.wfile.write(
                f"data: {json.dumps({'type': 'hello', 'state': snapshot()}, ensure_ascii=False)}\n\n".encode()
            )
            self.wfile.flush()
            while True:
                try:
                    ev = q.get(timeout=12)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            BUS.unsubscribe(q)

    def do_POST(self):  # noqa: N802
        p = self.path.split("?")[0]
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            body = {}

        if p == "/api/start":
            with JOB_LOCK:
                if JOB["alive"]:
                    self._json({"ok": False, "msg": "已有任务在跑"})
                    return
                JOB.update(alive=True, stop=False, opts=body, done=0,
                           total=int(body.get("count") or 1))
            threading.Thread(target=_worker, args=(body,), daemon=True).start()
            self._json({"ok": True})
            return

        if p == "/api/stop":
            with JOB_LOCK:
                JOB["stop"] = True
            self._json({"ok": True})
            return

        self._json({"error": "not found"}, 404)


# ==== 内嵌页面（由 flow.html 自动生成，改样式请改 flow.html 后重跑 build_embed.py）====
PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>飞友 MCP · 注册控制台</title>
<style>
  :root{
    --bg:#080b10; --panel:#0e141c; --panel2:#121a24; --line:#1e2a37;
    --txt:#e6edf3; --dim:#7d8fa3; --dim2:#4a5a6b;
    --cyan:#22d3ee; --green:#34d399; --amber:#fbbf24; --red:#f87171; --violet:#a78bfa;
    --mono:"SF Mono",ui-monospace,Menlo,Consolas,monospace;
  }
  *{box-sizing:border-box;margin:0;padding:0}
  body{
    background:
      radial-gradient(900px 500px at 15% -10%, #0d2430 0%, transparent 60%),
      radial-gradient(700px 400px at 90% 0%, #1a1330 0%, transparent 55%),
      var(--bg);
    color:var(--txt);
    font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;
    min-height:100vh;padding:24px 22px 36px;
  }
  .wrap{max-width:1460px;margin:0 auto}

  header{display:flex;align-items:flex-end;justify-content:space-between;gap:18px;flex-wrap:wrap;margin-bottom:18px}
  h1{font-size:21px;font-weight:650;letter-spacing:.3px;display:flex;align-items:center;gap:10px}
  h1 .dot{width:9px;height:9px;border-radius:50%;background:var(--dim2);transition:.3s}
  h1 .dot.on{background:var(--green);box-shadow:0 0 0 4px rgba(52,211,153,.13);animation:pulse 1.2s infinite}
  .sub{color:var(--dim);font-size:12.5px;margin-top:6px;line-height:1.6}
  .sub code{font-family:var(--mono);color:var(--cyan);font-size:12px}

  .badge{
    font-family:var(--mono);font-size:11.5px;padding:4px 10px;border-radius:20px;
    border:1px solid var(--line);color:var(--dim);background:var(--panel2);font-weight:400;
  }
  .badge.run{border-color:rgba(34,211,238,.5);color:var(--cyan);background:rgba(34,211,238,.1)}
  .badge.ok{border-color:rgba(52,211,153,.5);color:var(--green);background:rgba(52,211,153,.1)}
  .badge.err{border-color:rgba(248,113,113,.5);color:var(--red);background:rgba(248,113,113,.1)}

  .bar{
    display:flex;align-items:center;gap:14px;flex-wrap:wrap;
    background:var(--panel);border:1px solid var(--line);border-radius:13px;
    padding:13px 16px;margin-bottom:14px;
  }
  .fld{display:flex;align-items:center;gap:7px;font-size:12px;color:var(--dim)}
  .fld input{
    background:#070b10;border:1px solid var(--line);border-radius:7px;color:var(--txt);
    font-family:var(--mono);font-size:12.5px;padding:7px 10px;width:76px;outline:none;transition:.15s;
  }
  .fld input:focus{border-color:var(--cyan);box-shadow:0 0 0 3px rgba(34,211,238,.1)}
  .fld input.wide{width:180px}
  .fld input.pw{width:190px;letter-spacing:1px}
  .btn{
    background:var(--panel2);border:1px solid var(--line);color:var(--txt);
    padding:8px 18px;border-radius:8px;font-size:12.5px;cursor:pointer;
    transition:.16s;font-family:inherit;white-space:nowrap;text-decoration:none;display:inline-block;
  }
  .btn:hover:not(:disabled){border-color:var(--cyan);color:var(--cyan)}
  .btn:disabled{opacity:.38;cursor:not-allowed}
  .btn.primary{background:rgba(34,211,238,.14);border-color:rgba(34,211,238,.55);color:var(--cyan);font-weight:600}
  .btn.primary:hover:not(:disabled){background:rgba(34,211,238,.24)}
  .btn.danger:hover:not(:disabled){border-color:var(--red);color:var(--red)}
  .bar .sp{flex:1}

  .stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:14px}
  .stat{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 17px;position:relative;overflow:hidden}
  .stat::before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--line)}
  .stat.a::before{background:var(--cyan)} .stat.b::before{background:var(--green)}
  .stat.c::before{background:var(--amber)} .stat.d::before{background:var(--violet)}
  .stat .k{font-size:11px;color:var(--dim);letter-spacing:.6px;text-transform:uppercase}
  .stat .v{font-family:var(--mono);font-size:24px;font-weight:600;margin-top:5px;letter-spacing:-.5px}
  .stat .u{font-size:12px;color:var(--dim2);margin-left:4px}

  .main{display:grid;grid-template-columns:1fr 400px;gap:14px;align-items:start}
  @media(max-width:1120px){.main{grid-template-columns:1fr}}
  .panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;overflow:hidden}
  .ph{display:flex;align-items:center;gap:9px;padding:12px 16px;border-bottom:1px solid var(--line);
      background:linear-gradient(180deg,#101822,#0d131a)}
  .ph .t{font-size:13px;font-weight:600;letter-spacing:.4px}
  .ph .tag{font-family:var(--mono);font-size:10.5px;color:var(--dim2);margin-left:auto}
  .ph .live{width:7px;height:7px;border-radius:50%;background:var(--dim2);transition:.3s}
  .ph .live.run{background:var(--green);animation:pulse 1.1s infinite}
  @keyframes pulse{0%,100%{opacity:1}50%{opacity:.45}}

  .pipe{padding:8px 16px 14px}
  .step{display:grid;grid-template-columns:34px 1fr auto;gap:12px;padding:10px 0;position:relative}
  .step:not(:last-child)::before{content:"";position:absolute;left:16px;top:36px;bottom:-6px;width:1.5px;background:#27374a;transition:.3s}
  .step.done:not(:last-child)::before{background:linear-gradient(180deg,var(--green),rgba(52,211,153,.18))}
  .step.run:not(:last-child)::before{background:linear-gradient(180deg,var(--cyan),#27374a)}
  .num{width:34px;height:34px;border-radius:50%;display:grid;place-items:center;
       font-family:var(--mono);font-size:12.5px;font-weight:600;
       background:var(--panel2);border:1.5px solid var(--line);color:var(--dim2);
       transition:.25s;position:relative;z-index:1}
  .step.run .num{border-color:var(--cyan);color:#06232b;background:var(--cyan);animation:ring 1.4s infinite}
  @keyframes ring{0%{box-shadow:0 0 0 0 rgba(34,211,238,.45)}70%{box-shadow:0 0 0 9px rgba(34,211,238,0)}100%{box-shadow:0 0 0 0 rgba(34,211,238,0)}}
  .step.done .num{border-color:var(--green);background:rgba(52,211,153,.1)}
  .step.done .num span{opacity:0}
  .step.done .num::after{content:"✓";position:absolute;font-size:13px;color:var(--green)}
  .step.warn .num{border-color:var(--amber);background:rgba(251,191,36,.09)}
  .step.warn .num span{opacity:0}
  .step.warn .num::after{content:"!";position:absolute;font-size:14px;color:var(--amber);font-weight:700}
  .step.fail .num{border-color:var(--red);background:rgba(248,113,113,.1)}
  .step.fail .num span{opacity:0}
  .step.fail .num::after{content:"✕";position:absolute;font-size:12px;color:var(--red)}
  .step .body .t{font-size:13.5px;font-weight:550;color:var(--dim);transition:.25s}
  .step.run .body .t{color:var(--txt)} .step.done .body .t{color:#c3d0dd}
  .step .body .s{font-family:var(--mono);font-size:11px;color:var(--dim2);margin-top:3px}
  .step .out{font-family:var(--mono);font-size:11.5px;color:var(--cyan);text-align:right;
             max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
             opacity:0;transform:translateX(-6px);transition:.28s}
  .step.done .out,.step.warn .out,.step.fail .out{opacity:1;transform:none}
  .step.warn .out{color:var(--amber)} .step.fail .out{color:var(--red)}
  .step.run .out{opacity:1;transform:none;color:var(--dim)}

  .qlist{max-height:470px;overflow-y:auto;padding:5px 0}
  .qlist::-webkit-scrollbar{width:7px}
  .qlist::-webkit-scrollbar-thumb{background:#243040;border-radius:4px}
  .qi{display:grid;grid-template-columns:22px 1fr auto;gap:9px;align-items:center;
      padding:8px 14px;border-left:2px solid transparent;transition:.2s}
  .qi .ix{font-family:var(--mono);font-size:10.5px;color:var(--dim2);text-align:center}
  .qi .em{font-family:var(--mono);font-size:11.3px;color:var(--dim);overflow:hidden;
          text-overflow:ellipsis;white-space:nowrap}
  .qi .pt{font-family:var(--mono);font-size:11px;color:var(--dim2);white-space:nowrap}
  .qi.cur{background:rgba(34,211,238,.07);border-left-color:var(--cyan)}
  .qi.cur .em{color:var(--txt)}
  .qi.ok .em{color:#b9c7d4} .qi.ok .pt{color:var(--green)}
  .qi.bad .em{color:#8b9aa9} .qi.bad .pt{color:var(--amber)}
  .qi .led{width:6px;height:6px;border-radius:50%;background:var(--dim2);
           display:inline-block;margin-right:6px;vertical-align:1px}
  .qi.cur .led{background:var(--cyan);animation:pulse 1s infinite}
  .qi.ok .led{background:var(--green)} .qi.bad .led{background:var(--amber)}
  .empty{padding:26px 16px;text-align:center;color:var(--dim2);font-size:12px}

  .log{margin-top:14px}
  .term{font-family:var(--mono);font-size:11.8px;line-height:1.8;padding:13px 16px;
        height:230px;overflow-y:auto;background:#070a0e}
  .term::-webkit-scrollbar{width:7px}
  .term::-webkit-scrollbar-thumb{background:#1e2a37;border-radius:4px}
  .ln{display:flex;gap:9px;white-space:pre-wrap;word-break:break-all}
  .ln .ts{color:#3d4d5e;flex-shrink:0}
  .ln .tx{color:#93a5b8}
  .ln.g .tx{color:var(--green)} .ln.c .tx{color:var(--cyan)}
  .ln.a .tx{color:var(--amber)} .ln.r .tx{color:var(--red)}
  .ln.d .tx{color:var(--dim2)}

  .notes{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-top:14px}
  @media(max-width:1120px){.notes{grid-template-columns:repeat(2,1fr)}}
  .note{background:var(--panel);border:1px solid var(--line);border-radius:11px;padding:12px 15px}
  .note .h{font-size:12px;font-weight:600;margin-bottom:4px}
  .note .p{font-size:11.5px;color:var(--dim);line-height:1.6}
  .note .p b{color:var(--cyan);font-weight:600}
  .note.w .h{color:var(--amber)} .note.w .p b{color:var(--amber)}

  .toast{
    position:fixed;left:50%;bottom:26px;transform:translate(-50%,20px);
    background:#1a2331;border:1px solid var(--line);border-radius:10px;
    padding:11px 20px;font-size:12.5px;color:var(--txt);opacity:0;
    transition:.25s;pointer-events:none;z-index:99;
  }
  .toast.show{opacity:1;transform:translate(-50%,0)}
  .toast.err{border-color:rgba(248,113,113,.6);color:#fca5a5}
</style>
</head>
<body>
<div class="wrap">

  <header>
    <div>
      <h1><span class="dot" id="hdot"></span>飞友 MCP · 批量注册控制台
        <span class="badge" id="badge">连接中…</span>
      </h1>
      <div class="sub">
        目标 <code>ai.variflight.com</code> ·
        邮箱 <code>任意前缀@congmingdan.cc.cd</code> 全域收信 · 密码统一 <code>bxc199206</code> ·
        <b style="color:#c3d0dd">串行：上一个账号验证完成后才开始下一个</b>
      </div>
    </div>
    <a class="btn" href="/api/export">导出 keys.csv</a>
  </header>

  <div class="bar">
    <label class="fld">账号数<input id="f-count" type="number" value="3" min="1" max="50"></label>
    <label class="fld">间隔秒<input id="f-gap" type="number" value="300" min="0" max="900"></label>
    <label class="fld">Key 名称<input id="f-name" type="text" class="wide" value="测试"></label>
    <label class="fld">应用密码<input id="f-pw" type="password" class="pw" placeholder="留空读环境变量"></label>
    <div class="sp"></div>
    <button class="btn primary" id="btn-start">▶ 开始</button>
    <button class="btn danger" id="btn-stop" disabled>■ 停止</button>
  </div>

  <div class="stats">
    <div class="stat a"><div class="k">本轮进度</div><div class="v"><span id="s-done">0</span><span class="u" id="s-total">/ 0</span></div></div>
    <div class="stat b"><div class="k">累计积分</div><div class="v" id="s-pts">0</div></div>
    <div class="stat c"><div class="k">折合额度</div><div class="v">¥<span id="s-cny">0</span></div></div>
    <div class="stat d"><div class="k">真实 Key</div><div class="v" id="s-key">0</div></div>
  </div>

  <div class="main">
    <div class="panel">
      <div class="ph">
        <div class="live" id="live"></div>
        <div class="t">单账号处理流水线</div>
        <div class="tag" id="cur-label">待启动</div>
      </div>
      <div class="pipe" id="pipe"></div>
    </div>

    <div class="panel">
      <div class="ph"><div class="t">账号队列</div><div class="tag" id="q-tag">串行</div></div>
      <div class="qlist" id="queue"><div class="empty">点「开始」后自动填充</div></div>
    </div>
  </div>

  <div class="panel log">
    <div class="ph"><div class="t">实时日志</div><div class="tag" id="log-tag">SSE</div></div>
    <div class="term" id="term"></div>
  </div>

  <div class="notes">
    <div class="note"><div class="h">⚡ 纯 HTTP，不开浏览器</div>
      <div class="p">全程调 <b>JSON / form 接口</b>，无 Chromium、无验证码。单号约 90s，其中 80s 在等站点回信。</div></div>
    <div class="note w"><div class="h">⏳ 两段压不掉的等待</div>
      <div class="p">激活邮件 <b>10~40s</b>；积分激活后 <b>20~30s</b> 才入账。结束会自动 sweep 补。</div></div>
    <div class="note"><div class="h">🔑 Key 只显示一次</div>
      <div class="p">列表接口只回 <b>sk-****</b>，真 Key 仅在创建响应里出现 → 建完立刻入库。</div></div>
    <div class="note w"><div class="h">📌 三个硬限制</div>
      <div class="p">每号最多 <b>30 Key</b>；赠送积分 <b>30 天到期</b>；<b>1 积分 = 0.01 元</b>。</div></div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
const STEPS = [
  {k:"variant", t:"生成随机邮箱", s:"congmingdan.cc.cd 任意前缀，全收转发 Gmail"},
  {k:"register",t:"提交注册",     s:"POST /api/v1/platform/auth/register"},
  {k:"mail",    t:"等待激活邮件", s:"IMAP · since 时间戳过滤，防串号"},
  {k:"parse",   t:"解析激活码",   s:"从邮件正文提取 email + code"},
  {k:"activate",t:"激活账号",     s:"GET /auth/activate?email=&code="},
  {k:"login",   t:"登录换 token", s:"POST /auth/login (form-urlencoded)"},
  {k:"key",     t:"创建 API Key", s:'POST /api-keys/ {"key_name":"…"}'},
  {k:"points",  t:"等积分到账",   s:"GET /auth/me → grant_balance"},
  {k:"save",    t:"落库 + 导表",  s:"SQLite → keys.csv / keys.xlsx"}
];

const $ = id => document.getElementById(id);
const pipeEl = $("pipe"), queueEl = $("queue"), termEl = $("term");
const rows = new Map();
let running = false, runCount = 0, curEmail = "", hasPw = false;

STEPS.forEach((s, i) => {
  const d = document.createElement("div");
  d.className = "step"; d.id = "st-" + s.k;
  d.innerHTML = '<div class="num"><span>' + (i + 1) + '</span></div>' +
    '<div class="body"><div class="t">' + s.t + '</div><div class="s">' + s.s + '</div></div>' +
    '<div class="out"></div>';
  pipeEl.appendChild(d);
});

function setStep(k, state, out) {
  const el = $("st-" + k);
  if (!el) return;
  el.className = "step" + (state ? " " + state : "");
  if (out !== undefined) el.querySelector(".out").textContent = out;
}
function resetSteps() { STEPS.forEach(function (s) { setStep(s.k, "", ""); }); }

function log(text, level) {
  const ts = new Date().toTimeString().slice(0, 8);
  const ln = document.createElement("div");
  ln.className = "ln " + (level || "");
  const a = document.createElement("span"); a.className = "ts"; a.textContent = ts;
  const b = document.createElement("span"); b.className = "tx"; b.textContent = text;
  ln.appendChild(a); ln.appendChild(b);
  termEl.appendChild(ln);
  termEl.scrollTop = termEl.scrollHeight;
}
function toast(msg, isErr) {
  const t = $("toast");
  t.textContent = msg;
  t.className = "toast show" + (isErr ? " err" : "");
  clearTimeout(t._h);
  t._h = setTimeout(function () { t.className = "toast"; }, 2800);
}
function badge(text, cls) {
  const b = $("badge");
  b.textContent = text; b.className = "badge " + (cls || "");
  $("hdot").className = "dot" + (cls === "run" ? " on" : "");
  $("live").className = "live" + (cls === "run" ? " run" : "");
}

function addRow(email, cls) {
  if (rows.has(email)) return rows.get(email);
  const e = queueEl.querySelector(".empty");
  if (e) e.remove();
  const el = document.createElement("div");
  el.className = "qi " + (cls || "cur");
  el.innerHTML = '<div class="ix"></div><div class="em"><span class="led"></span></div><div class="pt">…</div>';
  el.querySelector(".em").appendChild(document.createTextNode(email));
  queueEl.appendChild(el);
  rows.set(email, el);
  renumber();
  queueEl.scrollTop = queueEl.scrollHeight;
  return el;
}
function renumber() {
  let i = 0;
  queueEl.querySelectorAll(".qi").forEach(function (el) {
    el.querySelector(".ix").textContent = String(++i).padStart(2, "0");
  });
}
function setRow(email, cls, label) {
  const el = rows.get(email);
  if (!el) return;
  el.className = "qi " + cls;
  if (label !== undefined) el.querySelector(".pt").textContent = label;
}

function setStats(done, total, pts, keys) {
  $("s-done").textContent = done;
  $("s-total").textContent = "/ " + total;
  $("s-pts").textContent = Number(pts).toLocaleString();
  $("s-cny").textContent = (Number(pts) / 100).toFixed(0);
  $("s-key").textContent = keys;
}

function handle(ev) {
  if (ev.type === "hello") {
    const st = ev.state || {};
    hasPw = !!st.has_password;
    markPw();
    setStats(0, 0, st.stats ? st.stats.points : 0, st.stats ? st.stats.keys : 0);
    (st.accounts || []).forEach(function (a) {
      const el = addRow(a.email, a.points > 0 ? "ok" : "bad");
      el.querySelector(".pt").textContent = a.points > 0 ? a.points : "0";
    });
    if (st.running) { badge("运行中", "run"); running = true; lockUI(true); }
    else badge("就绪", "ok");
    return;
  }
  if (ev.type === "run_start") {
    resetSteps();
    runCount = ev.total || 0; running = true; lockUI(true);
    badge("运行中", "run");
    $("cur-label").textContent = "准备中…";
    setStats(0, runCount, $("s-pts").textContent.replace(/,/g, ""), $("s-key").textContent);
    queueEl.innerHTML = ""; rows.clear();
    return;
  }
  if (ev.type === "account_start") {
    curEmail = ev.email;
    addRow(ev.email, "cur");
    $("cur-label").textContent = "第 " + (ev.index + 1) + " / " + runCount + " 号";
    resetSteps();
    return;
  }
  if (ev.type === "step") {
    setStep(ev.step, ev.state, ev.out);
    if (ev.step === "points" && (ev.state === "warn" || ev.state === "fail")) {
      setRow(curEmail, "bad", "0");
    }
    return;
  }
  if (ev.type === "account_done") {
    const okPts = ev.points > 0;
    setRow(ev.email, okPts ? "ok" : "bad", okPts ? String(ev.points) : "0");
    $("s-done").textContent = Number($("s-done").textContent) + 1;
    $("cur-label").textContent = "已完成 " + (ev.index + 1) + " 号";
    return;
  }
  if (ev.type === "point_fix") { setRow(ev.email, "ok", String(ev.points)); return; }
  if (ev.type === "stats") {
    setStats($("s-done").textContent, runCount, ev.points || 0, ev.keys || 0);
    return;
  }
  if (ev.type === "run_end") {
    running = false; lockUI(false);
    badge(ev.ok ? "已完成" : "已结束", ev.ok ? "ok" : "err");
    $("cur-label").textContent = ev.ok ? "本轮完成" : "已停止";
    return;
  }
  if (ev.type === "log") { log(ev.text, ev.level); }
}

let es = null;
function connect() {
  es = new EventSource("/api/events");
  es.onopen = function () {
    if (!running) badge("就绪", "ok");
    $("log-tag").textContent = "SSE 已连接";
  };
  es.onmessage = function (e) {
    try { handle(JSON.parse(e.data)); } catch (err) { console.error(err); }
  };
  es.onerror = function () {
    badge("连接断开", "err");
    $("log-tag").textContent = "断开，自动重连";
  };
}

function markPw() {
  const el = $("f-pw");
  if (hasPw) {
    el.placeholder = "已保存 ✓ 可留空";
    el.title = "密码已保存在本机 .gmail_pw，留空即沿用";
    if (!el.value) el.style.borderColor = "rgba(52,211,153,.45)";
  } else {
    el.placeholder = "16 位应用密码";
    el.style.borderColor = "";
  }
}

function lockUI(on) {
  $("btn-start").disabled = on;
  $("btn-stop").disabled = !on;
  ["f-count", "f-gap", "f-name", "f-pw"].forEach(function (id) { $(id).disabled = on; });
}

$("btn-start").onclick = async function () {
  const body = {
    count: Number($("f-count").value) || 1,
    gap: Number($("f-gap").value) || 0,
    key_name: $("f-name").value || "测试",
    mail_password: $("f-pw").value || "",
    grant_wait: 45
  };
  if (body.count > 30) { toast("单轮建议 ≤ 30 个，避免风控", true); return; }

  // 没密码就别让它跑起来再报错，当场拦住
  if (!body.mail_password && !hasPw) {
    toast("先在上方「应用密码」填 16 位密码，填一次就记住了", true);
    $("f-pw").focus();
    $("f-pw").style.borderColor = "var(--red)";
    setTimeout(function () { $("f-pw").style.borderColor = ""; }, 2200);
    return;
  }

  termEl.innerHTML = "";
  try {
    const r = await fetch("/api/start", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
    const j = await r.json();
    if (!j.ok) toast(j.msg || "启动失败", true);
    else {
      badge("运行中", "run"); lockUI(true);
      if (body.mail_password) { hasPw = true; markPw(); }
    }
  } catch (e) {
    toast("连不上后端，请用 webapp.py 启动", true);
  }
};

$("btn-stop").onclick = async function () {
  try { await fetch("/api/stop", { method: "POST" }); badge("停止中…", "run"); }
  catch (e) { toast("停止请求失败", true); }
};

(function init() {
  fetch("/api/state")
    .then(function (r) { return r.json(); })
    .then(function (st) {
      hasPw = !!st.has_password;
      markPw();
      setStats(0, 0, st.stats.points, st.stats.keys);
      if (st.accounts.length) {
        queueEl.innerHTML = "";
        st.accounts.forEach(function (a) {
          const el = addRow(a.email, a.points > 0 ? "ok" : "bad");
          el.querySelector(".pt").textContent = a.points > 0 ? a.points : "0";
        });
      }
      badge(st.running ? "运行中" : "就绪", st.running ? "run" : "ok");
      log("已连接控制台 · 库内 " + st.stats.total + " 个账号 · 累计 " + st.stats.points + " 积分", "c");
      connect();
    })
    .catch(function () {
      badge("未连接", "err");
      log("拿不到 /api/state —— 请用 webapp.py 启动，不要直接双击打开本文件", "r");
      $("log-tag").textContent = "离线";
    });
})();
</script>
</body>
</html>
"""

def main() -> None:
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    print(f"\n  控制台已启动 →  http://127.0.0.1:{PORT}\n", flush=True)
    print(f"  账号库: {HERE / 'pool.sqlite3'}", flush=True)
    print("  Ctrl+C 停止\n", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出", flush=True)


if __name__ == "__main__":
    main()
