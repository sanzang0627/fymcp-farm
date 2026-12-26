"""邮箱池：为每个待注册账号产出地址，并从收件箱里捞出验证链接。

三种 provider：
  * gmail_alias  —— Gmail 点号别名。a.b@gmail.com / a.bc@gmail.com ... 站点视为新邮箱，
                    邮件全进同一个 Gmail 收件箱。零成本、量最大，是主路径。
  * imap_catchall —— 自有域名 catch-all，最稳，注册站对自有域名没有对 gmail 的额外提防。
  * mailtm       —— mail.tm 临时邮箱 API，开箱可用，但域名多被拉黑。

关键：Gmail 收件箱是"共用"的，所以必须用 since 时间戳 + 已用链接去重，
否则 A 号会拿到 B 号的激活链接。
"""
from __future__ import annotations

import asyncio
import email
import imaplib
import os
import re
import string
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Iterable

import httpx

import emailnorm
import gmaildots

ALPHABET = string.ascii_lowercase + string.digits


def rand_token(n: int = 8, alphabet: str = ALPHABET) -> str:
    return "".join(random_choice(alphabet) for _ in range(n))


def random_choice(alphabet: str) -> str:
    import random
    return random.choice(alphabet)


def _env(v: str) -> str:
    if isinstance(v, str) and v.startswith("ENV:"):
        return os.environ.get(v[4:], "")
    return v


@dataclass
class VerifyHit:
    url: str | None = None
    code: str | None = None
    subject: str = ""
    ts: float = 0.0
    raw: str = ""

    def __bool__(self) -> bool:
        return bool(self.url or self.code)


def extract(text: str, url_re: str, code_re: str, subject: str = "",
            ts: float = 0.0) -> VerifyHit:
    hit = VerifyHit(subject=subject, ts=ts, raw=text[:3000])
    m = re.search(url_re, text, re.I)
    if m:
        hit.url = m.group(0).rstrip(").,;\"'")
    m2 = re.search(code_re, text)
    if m2:
        hit.code = m2.group(1)
    return hit


def _decode_msg(raw: bytes) -> tuple[str, str, float]:
    """返回 (正文, 主题, 时间戳)。"""
    msg = email.message_from_bytes(raw)
    subject = ""
    try:
        from email.header import decode_header, make_header
        subject = str(make_header(decode_header(msg.get("Subject", ""))))
    except Exception:
        subject = msg.get("Subject", "") or ""

    ts = 0.0
    try:
        ts = parsedate_to_datetime(msg.get("Date")).timestamp()
    except Exception:
        ts = 0.0

    chunks: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            if part.get_content_type() not in ("text/plain", "text/html"):
                continue
            payload = part.get_payload(decode=True) or b""
            cs = part.get_content_charset() or "utf-8"
            try:
                chunks.append(payload.decode(cs, "ignore"))
            except LookupError:
                chunks.append(payload.decode("utf-8", "ignore"))
    else:
        payload = msg.get_payload(decode=True) or b""
        cs = msg.get_content_charset() or "utf-8"
        try:
            chunks.append(payload.decode(cs, "ignore"))
        except LookupError:
            chunks.append(payload.decode("utf-8", "ignore"))
    return "\n".join(chunks), subject, ts


# --------------------------------------------------------------------------- #
#  IMAP 通用底座（Gmail 与自有域名共用同一套取信逻辑）
# --------------------------------------------------------------------------- #
class IMAPBase:
    def __init__(self, address: str, cfg: dict[str, Any], creds: dict[str, Any]) -> None:
        self.address = address
        self.cfg = cfg
        self.creds = creds
        self.url_re = cfg.get("verify_url_regex", r"https?://\S+")
        self.code_re = cfg.get("verify_code_regex", r"\b(\d{6})\b")
        self.from_contains = (cfg.get("from_contains") or "").strip()

    # ---- 文件夹名解析：Gmail 的 All Mail 在中文账号里是 UTF-7 编码，必须按 \All 标志找 ----
    @staticmethod
    def _resolve_folder(conn, want: str) -> str:
        want = (want or "").strip()
        if want and want.upper() != "AUTO":
            return f'"{want}"' if any(ch in want for ch in ' []') else want
        try:
            typ, boxes = conn.list()
        except Exception:
            return "INBOX"
        for b in boxes or []:
            s = b.decode("utf-8", "ignore") if isinstance(b, bytes) else str(b)
            if "\\All" in s:
                m = re.search(r'"([^"]*)"\s*$', s)
                if m:
                    return f'"{m.group(1)}"'
        return "INBOX"

    # ---- 同步：搜 + 取最新若干封 ----
    def _search_raw(self, since_ts: float) -> list[tuple[float, str, str]]:
        host = self.creds["host"]
        port = int(self.creds.get("port", 993))
        user = _env(self.creds["user"])
        pwd = _env(self.creds["password"])
        scan_last = int(self.creds.get("scan_last", 15))

        conn = imaplib.IMAP4_SSL(host, port)
        try:
            conn.login(user, pwd)
            folder = self._resolve_folder(conn, self.creds.get("folder", "AUTO"))
            typ, _ = conn.select(folder, readonly=True)
            if typ != "OK":
                conn.select("INBOX", readonly=True)

            day = time.strftime("%d-%b-%Y", time.localtime(max(since_ts - 86400, 0)))
            criteria = ["SINCE", day]
            if self.from_contains:
                criteria += ["FROM", self.from_contains]
            typ, data = conn.search(None, *criteria)
            if typ != "OK" or not data or not data[0]:
                return []
            ids = data[0].split()[-scan_last:]

            out: list[tuple[float, str, str]] = []
            for i in ids:
                # PEEK：不把邮件标记为已读，方便人工复核
                typ, msg_data = conn.fetch(i, "(BODY.PEEK[])")
                if typ != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                    continue
                body, subject, ts = _decode_msg(msg_data[0][1])
                out.append((ts, subject, body))
            return out
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    async def wait_verify(self, timeout: int = 180, poll: int = 4,
                          since: float = 0.0,
                          reject: Iterable[str] = ()) -> VerifyHit:
        deadline = time.time() + timeout
        reject_set = set(reject)
        while time.time() < deadline:
            items = await asyncio.to_thread(self._search_raw, since)
            # 时间新的优先；只认 since 之后到的信
            for ts, subject, body in sorted(items, key=lambda x: x[0], reverse=True):
                if since and ts and ts < since - 60:      # 容 60s 时钟偏差
                    continue
                hit = extract(body, self.url_re, self.code_re, subject, ts)
                if not hit:
                    continue
                if hit.url and hit.url in reject_set:
                    continue
                return hit
            await asyncio.sleep(poll)
        return VerifyHit()


class GmailBox(IMAPBase):
    """点号别名：地址不同，信箱同一个，所以取信逻辑与 catch-all 完全一致。"""


class CatchAllBox(IMAPBase):
    pass


# --------------------------------------------------------------------------- #
#  mail.tm
# --------------------------------------------------------------------------- #
class MailTMBox:
    def __init__(self, base: str, address: str, password: str, token: str,
                 url_re: str, code_re: str) -> None:
        self.base = base
        self.address = address
        self.password = password
        self.token = token
        self.url_re = url_re
        self.code_re = code_re

    async def wait_verify(self, timeout: int = 180, poll: int = 3,
                          since: float = 0.0,
                          reject: Iterable[str] = ()) -> VerifyHit:
        deadline = time.time() + timeout
        reject_set = set(reject)
        headers = {"Authorization": f"Bearer {self.token}"}
        async with httpx.AsyncClient(base_url=self.base, timeout=30, headers=headers) as c:
            while time.time() < deadline:
                try:
                    r = await c.get("/messages")
                    if r.status_code == 200:
                        for msg in r.json().get("hydra:member", [])[:5]:
                            d = await c.get(f"/messages/{msg.get('id')}")
                            if d.status_code != 200:
                                continue
                            j = d.json()
                            blob = " ".join(str(x) for x in (j.get("text") or j.get("html") or []))
                            hit = extract(blob, self.url_re, self.code_re)
                            if hit and not (hit.url and hit.url in reject_set):
                                return hit
                except Exception:
                    pass
                await asyncio.sleep(poll)
        return VerifyHit()


# --------------------------------------------------------------------------- #
#  工厂：负责发地址 + 跳过已用过的变体
# --------------------------------------------------------------------------- #
class MailFactory:
    def __init__(self, cfg: dict[str, Any], used_emails: Iterable[str] = ()) -> None:
        self.cfg = cfg
        self.provider = cfg.get("provider", "gmail_alias")
        # 多 provider 顺序回退；不配则只有 provider 一个
        self.providers: list[str] = list(cfg.get("providers") or [self.provider])
        self.url_re = cfg.get("verify_url_regex", r"https?://\S+")
        self.code_re = cfg.get("verify_code_regex", r"\b(\d{6})\b")
        # 归一化后去重：站点就是这么判重的（去点 + 去 +tag + 小写）
        self._used = {emailnorm.normalize(e) for e in used_emails}
        self._blocked = {d.lower() for d in (cfg.get("blocked_domains") or [])}
        self._cursor = 0
        self._pool: list[str] = []
        self._tried: set[str] = set()
        if "gmail_alias" in self.providers:
            self._build_pool()

    # ---- Gmail 变体池 ----
    def _build_pool(self) -> None:
        a = self.cfg.get("alias", {})
        base_local = (a.get("base_local") or "").strip().lstrip("@")
        if "@" in base_local:
            base_local = base_local.split("@")[0]
        domain = a.get("domain", "gmail.com")
        if not base_local:
            raise ValueError("config.mail.alias.base_local 未填（你的 Gmail 前缀）")

        v = gmaildots.variants(
            base_local,
            min_dots=int(a.get("min_dots", 2)),
            max_dots=a.get("max_dots", 6),
            limit=int(a.get("pool_size", 0)) or None,
        )
        pool = [f"{x}@{domain}" for x in v]
        if a.get("skip_existing", True):
            pool = [e for e in pool if emailnorm.normalize(e) not in self._used]
        if not pool:
            raise ValueError(
                "变体池为空：站点已对邮箱归一化查重（去点/去 +tag/小写），"
                "该 Gmail 的变体全部不可用，请换邮箱源（mail.provider）"
            )
        self._pool = pool
        print(f"[邮箱] Gmail 点号变体池就绪：{len(pool)} 个可用 "
              f"（{base_local}@{domain}，{a.get('min_dots',2)}~{a.get('max_dots',6)} 点）")

    def _next_address(self) -> str:
        if "gmail_alias" in self.providers:
            if self._cursor >= len(self._pool):
                raise RuntimeError("变体池已耗尽，调大 max_dots 或换 Gmail 账号")
            addr = self._pool[self._cursor]
            self._cursor += 1
            return addr
        # 其他 provider 用随机地址
        tpl = self.cfg.get("address_template", "fy{rand8}@{domain}")
        return tpl.format(rand8=rand_token(8), domain=self.cfg.get("domain", "example.com"))

    # ---- DuckDuckGo Email Protection 私人别名 ----
    def _ddg_token(self) -> str:
        t = str(((self.cfg.get("ddg") or {}).get("token")) or "").strip()
        if t.startswith("ENV:"):
            t = os.environ.get(t[4:], "").strip()
        if not t:
            fp = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ddg_token")
            try:
                t = open(fp, encoding="utf-8").read().strip()
            except Exception:
                t = ""
        return t

    async def _ddg_new_address(self) -> str:
        """POST quack.duckduckgo.com/api/email/addresses → {"address":"xxxx"} → xxxx@duck.com"""
        token = self._ddg_token()
        if not token:
            raise RuntimeError(
                "缺 DuckDuckGo bearer token：去 duckduckgo.com/email 开通 Email Protection，"
                "从 quack.duckduckgo.com 的请求头里复制 Bearer，写入 fymcp-farm/.ddg_token")
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post("https://quack.duckduckgo.com/api/email/addresses",
                             headers={"authorization": f"Bearer {token}"})
        if r.status_code not in (200, 201):
            raise RuntimeError(f"DDG 生成地址失败 HTTP {r.status_code}: {r.text[:160]}")
        try:
            j = r.json()
        except Exception:
            raise RuntimeError(f"DDG 返回非 JSON: {r.text[:160]}")
        addr = str(j.get("address") or "").strip()
        if not addr:
            raise RuntimeError(f"DDG 返回里没有 address 字段: {r.text[:160]}")
        return addr if "@" in addr else f"{addr}@duck.com"

    async def new(self):
        """按 providers 顺序依次尝试，返回 (address, mailbox)。"""
        errs: list[str] = []
        for provider in self.providers:
            try:
                if provider == "gmail_alias":
                    addr = self._next_address()
                    if emailnorm.normalize(addr) in self._used:
                        errs.append(f"{provider}: 归一化后已存在 {addr}")
                        continue
                    return addr, GmailBox(addr, self.cfg, self.cfg["gmail"])

                if provider == "imap_catchall":
                    addr = self._next_address()
                    if emailnorm.domain_of(addr) in self._blocked:
                        errs.append(f"{provider}: 域名在 blocklist 里 {addr}")
                        continue
                    if emailnorm.normalize(addr) in self._used:
                        errs.append(f"{provider}: 归一化后已存在 {addr}")
                        continue
                    return addr, CatchAllBox(addr, self.cfg, self.cfg["imap"])

                if provider == "domain_catchall":
                    # 自有域名（DNS 在 Cloudflare）+ Cloudflare Email Routing 转发到 Gmail：
                    # 地址是任意前缀@域名（协议层就是不同地址），收信读同一个 Gmail 收件箱
                    addr = self._next_address()
                    if emailnorm.domain_of(addr) in self._blocked:
                        errs.append(f"{provider}: 域名在 blocklist 里 {addr}")
                        continue
                    if emailnorm.normalize(addr) in self._used:
                        errs.append(f"{provider}: 归一化后已存在 {addr}")
                        continue
                    return addr, GmailBox(addr, self.cfg, self.cfg["gmail"])

                if provider == "ddg_alias":
                    # DuckDuckGo Email Protection 的私人别名：随机 @duck.com，转发到你的 Gmail。
                    # 每条都是独立新地址，绕开站点的归一化判重。
                    addr = await self._ddg_new_address()
                    if emailnorm.normalize(addr) in self._used:
                        errs.append(f"{provider}: 归一化后已存在 {addr}")
                        continue
                    return addr, GmailBox(addr, self.cfg, self.cfg["gmail"])

                if provider == "mailtm":
                    base = self.cfg.get("mailtm", {}).get("base", "https://api.mail.tm")
                    last = ""
                    for _ in range(6):
                        addr = self._next_address()
                        pwd = rand_token(14)
                        async with httpx.AsyncClient(base_url=base, timeout=30) as c:
                            r = await c.post("/accounts", json={"address": addr, "password": pwd})
                            if r.status_code not in (200, 201):
                                last = f"{r.status_code} {r.text[:100]}"
                                continue
                            r = await c.post("/token", json={"address": addr, "password": pwd})
                            if r.status_code != 200:
                                last = f"token {r.status_code}"
                                continue
                            return addr, MailTMBox(base, addr, pwd, r.json()["token"],
                                                   self.url_re, self.code_re)
                    raise RuntimeError(f"mail.tm 建邮箱失败：{last}")

                raise ValueError(f"未知 mail.provider: {provider}")
            except Exception as e:  # noqa: BLE001
                errs.append(f"{provider}: {e}")
        raise RuntimeError("所有邮箱 provider 都失败：" + " | ".join(errs)[-500:])
