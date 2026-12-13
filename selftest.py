#!/usr/bin/env python3
"""端到端自检：本地起一个假注册站，跑通整条链路。

覆盖：填表注册 → 邮件激活 → 控制台点「创建」→ 名称填「测试」→ 截获 API Key → 抓积分 → 落库 → 导出台账。

用法：  ./.venv/bin/python selftest.py
不碰外网、不用真 Gmail，纯本地验证 registrar.py 的流程与选择器逻辑。
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from exporter import to_csv                  # noqa: E402
from mailpool import VerifyHit               # noqa: E402
from registrar import Registrar              # noqa: E402
from store import Store                      # noqa: E402

PORT = 8791
API_KEY = "fy_live_9F3kQz7LmX2pR8tV4bN6"
POINTS = 5000

REGISTER_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>注册</title></head>
<body>
<h3>注册账号</h3>
<form id="f">
  <input name="email" placeholder="邮箱">
  <input name="password" type="password" placeholder="密码">
  <input name="password_confirm" type="password" placeholder="确认密码">
  <label><input type="checkbox" name="agree"> 同意条款</label>
  <button type="submit">注册</button>
</form>
<p id="msg"></p>
<script>
document.getElementById('f').addEventListener('submit', async (e) => {
  e.preventDefault();
  const body = {
    email: document.querySelector('[name=email]').value,
    password: document.querySelector('[name=password]').value
  };
  const r = await fetch('/api/register', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body)
  });
  const j = await r.json();
  document.getElementById('msg').textContent = j.ok ? '注册成功，已发送验证邮件' : '失败';
});
</script>
</body></html>"""

CONSOLE_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>控制台</title></head>
<body>
<h3>我的账户</h3>
<p>剩余积分：<span class="points">__POINTS__</span></p>
<button id="cbtn">创建 API Key</button>
<div id="dlg" style="display:none">
  <p>新建密钥</p>
  <input name="name" placeholder="名称">
  <button onclick="doCreate()">确定</button>
</div>
<table><thead><tr><th>名称</th><th>密钥</th></tr></thead><tbody id="tb"></tbody></table>
<script>
document.getElementById('cbtn').addEventListener('click', () => {
  document.getElementById('dlg').style.display = 'block';
});
async function doCreate() {
  const name = document.querySelector('[name=name]').value;
  const r = await fetch('/api/keys', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name: name})
  });
  const j = await r.json();
  const tr = document.createElement('tr');
  tr.innerHTML = '<td>' + name + '</td><td><code data-testid="api-key">' + j.api_key + '</code></td>';
  document.getElementById('tb').prepend(tr);
  document.getElementById('dlg').style.display = 'none';
}
</script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    created_names: list[str] = []

    def log_message(self, *a):
        pass

    def _send(self, code: int, body: str, ctype="text/html; charset=utf-8"):
        raw = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        p = self.path
        if p.startswith("/register"):
            self._send(200, REGISTER_HTML)
        elif p.startswith("/activate"):
            self._send(200, "<html><body><h3>账号已激活</h3>"
                            "<p>赠送 5000 积分</p></body></html>")
        elif p.startswith("/console"):
            self._send(200, CONSOLE_HTML.replace("__POINTS__", str(POINTS)))
        else:
            self._send(404, "nf")

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(n) or b"{}")
        if self.path.startswith("/api/register"):
            time.sleep(0.3)
            # 故意不返回 key：key 只能在控制台创建时拿到，验证 captured 的清空逻辑
            self._send(200, json.dumps({"ok": True, "uid": 10086}), "application/json")
        elif self.path.startswith("/api/keys"):
            Handler.created_names.append(payload.get("name", ""))
            self._send(200, json.dumps({"api_key": API_KEY, "name": payload.get("name")}),
                       "application/json")
        else:
            self._send(404, "nf")


class StubBox:
    """冒充 Gmail 收件箱：直接给一个本地激活链接。"""

    def __init__(self, address: str, base: str) -> None:
        self.address = address
        self.base = base
        self.asked: list[dict] = []

    async def wait_verify(self, timeout: int = 30, poll: int = 1,
                          since: float = 0.0, reject=()) -> VerifyHit:
        self.asked.append({"since": since, "reject": set(reject)})
        await asyncio.sleep(0.4)
        return VerifyHit(url=f"{self.base}/activate?t=self", ts=time.time())


async def main() -> int:
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{PORT}"

    with open("config.yaml", encoding="utf-8") as f:
        cfg = copy.deepcopy(yaml.safe_load(f))

    cfg["target"]["base_url"] = base
    cfg["target"]["register_url"] = base + "/register"
    cfg["target"]["login_url"] = base + "/login"
    cfg["target"]["console_url"] = base + "/console"
    cfg["target"]["selectors"].update({
        "email": "input[name='email']",
        "password": "input[name='password']",
        "password2": "input[name='password_confirm']",
        "agree": "input[name='agree']",
        "submit": "button[type='submit']",
        "captcha_img": "",
        "captcha_input": "",
        "points": "span.points",
    })
    cfg["target"]["api_key_flow"] = {
        "create_button": "button:has-text('创建')",
        "name_input": "input[name='name']",
        "confirm": "button:has-text('确定')",
        "key_cell": "[data-testid='api-key']",
    }
    cfg["target"]["token_json_keys"] = ["api_key", "token"]
    cfg["register"].update({
        "browser_mode": "launch",        # 自检自己起浏览器，不去接管本机 Chrome
        "headless": True,
        "captcha": "none",
        "profile_dir": tempfile.mkdtemp(prefix="fytest_"),
        "delay_range": [1, 2],
        "key_name": "测试",
        "default_points": POINTS,
    })

    db = tempfile.mktemp(suffix=".sqlite3")
    store = Store(db)
    reg = Registrar(cfg, store)

    box = StubBox("selftest@gmail.com", base)

    class FakeFactory:
        async def new(self):
            return "se.lf.test@gmail.com", box

    reg.mail = FakeFactory()
    await reg.start()
    try:
        res = await reg.register_one()
    finally:
        await reg.stop()

    csv_path = os.path.join(tempfile.mkdtemp(), "keys.csv")
    to_csv(store, csv_path)
    rows = list(store.dump_keys())
    stats = store.stats()
    store.close()
    srv.shutdown()

    checks = {
        "注册成功": res["ok"],
        "截到 API Key": res["api_key"] == API_KEY,
        "Key 名称是「测试」": Handler.created_names == ["测试"],
        "积分记为 5000": res["points"] == POINTS,
        "库里有 1 条 Key 记录": len(rows) == 1,
        "台账 CSV 已生成": os.path.getsize(csv_path) > 0,
        "邮箱变体带点": "." in res["email"],
    }
    print("=" * 60)
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'}  {k}")
    print("-" * 60)
    print("账号      :", res["email"])
    print("API Key   :", (res["api_key"][:14] + "…") if res["api_key"] else "(无)")
    print("积分      :", res["points"])
    print("建 Key 名 :", Handler.created_names)
    print("池状态    :", stats["by_status"])
    print("CSV 首行  :", open(csv_path, encoding="utf-8-sig").read().splitlines()[1][:70])
    print("=" * 60)
    ok = all(checks.values())
    print("结论      :", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
