"""额度池调度：把 N 个账号的 token 拼成一条"看起来无限"的调用通道。

规则：
  1. 每次调用从池里挑 active + 未超额 + 最久未用 的账号（LRU）。
  2. 命中 402/429/"quota exceeded" → 该账号置 exhausted，自动换下一个重试。
  3. 成功调用额度 +1，写 usage_log 审计。
  4. 同一请求结果可走本地缓存（缓存命中不消耗额度），这是真正的省钱大头。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any

import httpx


class QuotaExhausted(Exception):
    pass


class AllAccountsDead(Exception):
    pass


def _cache_key(tool: str, args: dict[str, Any]) -> str:
    raw = json.dumps({"t": tool, "a": args}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


class TTLCache:
    """进程内 LRU+TTL 缓存。航班/舱位这类准实时数据 ttl 给 600s 就够省一大半。"""

    def __init__(self, ttl: int = 600, maxsize: int = 4096) -> None:
        self.ttl = ttl
        self.maxsize = maxsize
        self._d: dict[str, tuple[float, Any]] = {}
        self.hits = 0
        self.misses = 0

    def get(self, k: str):
        item = self._d.get(k)
        if not item:
            self.misses += 1
            return None
        ts, v = item
        if time.time() - ts > self.ttl:
            self._d.pop(k, None)
            self.misses += 1
            return None
        self.hits += 1
        return v

    def put(self, k: str, v: Any) -> None:
        if len(self._d) >= self.maxsize:
            oldest = min(self._d.items(), key=lambda kv: kv[1][0])[0]
            self._d.pop(oldest, None)
        self._d[k] = (time.time(), v)


class PoolClient:
    def __init__(self, cfg: dict[str, Any], store, cache_ttl: int = 600) -> None:
        self.cfg = cfg
        self.d = cfg["dispatcher"]
        self.store = store
        self.cache = TTLCache(ttl=cache_ttl)
        self._id = 0

    # ------------------------------------------------------------------ #
    def _next_id(self) -> int:
        self._id += 1
        return self._id

    @staticmethod
    def _cred(acc: dict[str, Any]) -> str:
        """优先用 API Key；没有 Key 的站才退回会话 token。"""
        return acc.get("api_key") or acc.get("token") or ""

    def _headers(self, token: str | None) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if token:
            h[self.d.get("auth_header", "Authorization")] = \
                self.d.get("auth_prefix", "Bearer ") + token
        return h

    @staticmethod
    def _parse(resp: httpx.Response) -> Any:
        txt = resp.text or ""
        # Streamable HTTP 的 SSE 分帧：取最后一条 data:
        stripped = txt.lstrip()
        if stripped.startswith("event:") or stripped.startswith("data:"):
            datas = [ln[5:].strip() for ln in txt.splitlines() if ln.startswith("data:")]
            if datas:
                txt = datas[-1]
        return json.loads(txt)

    def _is_quota_error(self, status: int, body: str) -> bool:
        q = self.d.get("quota_exhausted") or self.cfg["target"].get("quota_exhausted", {})
        if status in (q.get("http_status") or []):
            return True
        low = (body or "").lower()
        return any(s.lower() in low for s in (q.get("body_contains") or []))

    # ------------------------------------------------------------------ #
    async def _rpc(self, token: str | None, method: str, params: dict[str, Any]) -> Any:
        payload = {"jsonrpc": "2.0", "id": self._next_id(), "method": method, "params": params}
        url = self.d["mcp_url"]
        timeout = float(self.d.get("request_timeout", 60))
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as c:
            # 需要握手就先握手，失败不致命
            if method != "initialize":
                try:
                    await c.post(url, json={"jsonrpc": "2.0", "id": self._next_id(),
                                            "method": "initialize",
                                            "params": {"protocolVersion": "2024-11-05",
                                                       "capabilities": {},
                                                       "clientInfo": {"name": "pool", "version": "1.0"}}},
                                 headers=self._headers(token))
                except Exception:
                    pass
            r = await c.post(url, json=payload, headers=self._headers(token))

        if self._is_quota_error(r.status_code, r.text):
            raise QuotaExhausted(f"HTTP {r.status_code}: {r.text[:160]}")
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")

        data = self._parse(r)
        if isinstance(data, dict) and data.get("error"):
            err = json.dumps(data["error"], ensure_ascii=False)
            if self._is_quota_error(200, err):
                raise QuotaExhausted(err[:160])
            raise RuntimeError(err[:300])
        return data.get("result") if isinstance(data, dict) else data

    # ------------------------------------------------------------------ #
    async def list_tools(self) -> Any:
        acc = self.store.pick()
        if not acc:
            raise AllAccountsDead("额度池为空或全部耗尽，先跑 register")
        return await self._rpc(self._cred(acc), "tools/list", {})

    async def call_tool(self, tool: str, arguments: dict[str, Any] | None = None,
                        use_cache: bool = True) -> Any:
        args = arguments or {}
        ck = _cache_key(tool, args)
        if use_cache:
            cached = self.cache.get(ck)
            if cached is not None:
                return cached

        max_retry = int(self.d.get("max_retry", 3))
        tried: list[int] = []
        last_err: Exception | None = None
        for _ in range(max_retry):
            acc = self.store.pick(exclude=tried)
            if not acc:
                break
            tried.append(acc["id"])
            try:
                res = await self._rpc(self._cred(acc), "tools/call",
                                      {"name": tool, "arguments": args})
            except QuotaExhausted as e:
                self.store.mark_status(acc["id"], "exhausted", str(e))
                last_err = e
                continue
            except Exception as e:  # noqa: BLE001
                self.store.consume(acc["id"], tool, ok=0, http_status=0, msg=str(e))
                last_err = e
                continue
            self.store.consume(acc["id"], tool, ok=1)
            if use_cache:
                self.cache.put(ck, res)
            return res

        raise AllAccountsDead(
            f"重试 {max_retry} 次仍失败：{last_err or '池里没有可用账号'}"
        )

    def cache_report(self) -> dict[str, int]:
        total = self.cache.hits + self.cache.misses
        pct = (self.cache.hits / total * 100) if total else 0.0
        return {"hits": self.cache.hits, "misses": self.cache.misses,
                "hit_rate_pct": round(pct, 1)}


# --------------------------------------------------------------------------- #
async def _demo(cfg: dict[str, Any], store) -> None:
    c = PoolClient(cfg, store)
    tools = await c.list_tools()
    print(json.dumps(tools, ensure_ascii=False, indent=2)[:2000])


if __name__ == "__main__":
    import sys
    sys.path.insert(0, ".")
    import yaml
    from store import Store

    cfg = yaml.safe_load(open("config.yaml", encoding="utf-8"))
    st = Store(cfg.get("db_path", "./pool.sqlite3"))
    try:
        asyncio.run(_demo(cfg, st))
    finally:
        st.close()
