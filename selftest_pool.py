#!/usr/bin/env python3
"""池调度自检：模拟"某个账号额度已耗尽(429)"，验证自动换号 + 额度计数 + 缓存命中。

用法：  ./.venv/bin/python selftest_pool.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dispatcher import AllAccountsDead, PoolClient   # noqa: E402
from store import Store                              # noqa: E402

PORT = 8792
HITS = {"DEAD1": 0, "GOOD1": 0, "GOOD2": 0}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n) or b"{}"
        auth = self.headers.get("Authorization", "").replace("Bearer ", "").strip()
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {}
        method = payload.get("method", "")

        if method == "initialize":
            body = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2024-11-05"}}
            code = 200
        elif auth == "DEAD1":
            HITS["DEAD1"] += 1
            body = {"error": {"code": -32000, "message": "quota exceeded"}}
            code = 429
        else:
            if auth in HITS:
                HITS[auth] += 1
            body = {"jsonrpc": "2.0", "id": payload.get("id", 1),
                    "result": {"content": [{"type": "text", "text": f"served_by={auth}"}]}}
            code = 200

        raw_out = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw_out)))
        self.end_headers()
        self.wfile.write(raw_out)


async def main() -> int:
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    with open("config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["dispatcher"]["mcp_url"] = f"http://127.0.0.1:{PORT}/mcp"
    cfg["dispatcher"]["max_retry"] = 3

    store = Store(tempfile.mktemp(suffix=".sqlite3"))
    for email, tok in [("d@x.com", "DEAD1"), ("g1@x.com", "GOOD1"), ("g2@x.com", "GOOD2")]:
        store.upsert_pending(email, "pw")
        store.mark_registered(email, tok)

    c = PoolClient(cfg, store)
    r1 = await c.call_tool("searchFlightsByNumber", {"flightNo": "MU5101"})
    r2 = await c.call_tool("searchFlightsByNumber", {"flightNo": "MU5101"})   # 应命中缓存
    r3 = await c.call_tool("searchFlightsByNumber", {"flightNo": "CA1234"})   # 换参数→换号

    dead = [a for a in store.list_accounts() if a["email"] == "d@x.com"][0]
    print("=" * 58)
    print("第1次调用      :", r1["content"][0]["text"])
    print("第2次(同参)    :", r2["content"][0]["text"], "  ← 应为缓存，不换号")
    print("第3次(换参)    :", r3["content"][0]["text"])
    print("DEAD1 状态     :", dead["status"], "（应 exhausted）")
    print("上游真实命中数 :", HITS)
    print("缓存统计       :", c.cache_report())
    print("池子统计       :", store.stats())
    store.close()
    srv.shutdown()

    ok = (
        dead["status"] == "exhausted"
        and r1["content"][0]["text"] == r2["content"][0]["text"]
        and HITS["DEAD1"] == 1
        and HITS["GOOD1"] + HITS["GOOD2"] == 2
    )
    print("=" * 58)
    print("结论           :", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
