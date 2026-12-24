"""飞友 AI 开放平台（ai.variflight.com）纯 HTTP 客户端。

实测结论（2026-12-12 验证）：
  * 注册：POST /api/v1/platform/auth/register   —— JSON body
  * 登录：POST /api/v1/platform/auth/login      —— **form-urlencoded**（不是 JSON，JSON 会 422）
  * 激活：GET  /api/v1/platform/auth/activate?email=&code=
  * 重发：POST /api/v1/platform/auth/resend-activation?email=   —— code 永远返回 null
  * 用户：GET  /api/v1/platform/auth/me         —— 含 grant_balance（赠送积分）
  * 建Key：POST /api/v1/platform/api-keys/      —— JSON {"key_name": "..."}
  * 列Key：GET  /api/v1/platform/api-keys/
  * 鉴权：Authorization: Bearer <access_token>
  * 调 MCP：请求头 X-API-Key: sk-xxxx

重要：未激活也能登录、也能建 Key，但 grant_balance = 0。
      5000 积分是在「激活」之后才发放的，所以激活这一步省不掉。
"""
from __future__ import annotations

import html
import json
import random
import re
import string
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

BASE = "https://ai.variflight.com"

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

ALPHABET = string.ascii_lowercase + string.digits


class VFError(Exception):
    def __init__(self, msg: str, status: int = 0, body: Any = None) -> None:
        super().__init__(msg)
        self.status = status
        self.body = body


class AlreadyRegistered(VFError):
    """409：邮箱/用户名已被占用（站点对邮箱做了归一化去重）。"""


class EmailRejected(VFError):
    """422：邮箱被拒（域名黑名单 / 格式不合规）。"""


def rand(n: int = 8, alphabet: str = ALPHABET) -> str:
    return "".join(random.choice(alphabet) for _ in range(n))


def gen_username(prefix: str = "sz") -> str:
    """平台用户名唯一，用前缀+随机数字，长度控制在 6~20。"""
    return f"{prefix}{int(time.time()) % 100000}{rand(4, string.digits)}"


def gen_password() -> str:
    """满足常见强度要求：大写+小写+数字+符号。"""
    core = "".join(random.choices(string.ascii_letters + string.digits, k=10))
    return f"Fy!{core}"


def parse_activation(text: str) -> tuple[str, str] | None:
    """从邮件正文里抠出 (email, code)。兼容 &amp; 转义与相对链接。"""
    t = html.unescape(text)
    for m in re.finditer(r'(?:https?://[^\s"\'<>]*)?(/activate\?[^\s"\'<>]+)', t, re.I):
        qs = parse_qs(urlparse(m.group(1)).query)
        email = (qs.get("email") or [""])[0]
        code = (qs.get("code") or [""])[0]
        if email and code:
            return email, code
    # 兜底：直接找 email=...&code=... 的裸串
    m = re.search(r'email=([^&\s"\'<>]+)&(?:amp;)?code=([A-Za-z0-9\-_]+)', t)
    if m:
        return m.group(1), m.group(2)
    return None


def parse_reset(text: str) -> tuple[str, str] | None:
    """从重置密码邮件里抠出 (email, code)。"""
    t = html.unescape(text)
    for m in re.finditer(r'(?:https?://[^\s"\'<>]*)?(/reset-password\?[^\s"\'<>]+)', t, re.I):
        qs = parse_qs(urlparse(m.group(1)).query)
        e = (qs.get("email") or [""])[0]
        c = (qs.get("code") or [""])[0]
        if e and c:
            return e, c
    m = re.search(r'email=([^&\s"\'<>]+)&(?:amp;)?code=([A-Za-z0-9\-_]+)', t)
    if m:
        return m.group(1), m.group(2)
    m = re.search(r'\bcode[=：:\s]+([A-Za-z0-9]{6,12})\b', t, re.I)
    if m:
        return "", m.group(1)
    return None


class VFClient:
    def __init__(self, base: str = BASE, timeout: float = 30.0) -> None:
        self.base = base.rstrip("/")
        self.timeout = timeout
        self._c = httpx.Client(
            base_url=self.base,
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": UA,
                "Origin": self.base,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
        )

    def close(self) -> None:
        self._c.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # ---------------- 内部 ----------------
    def _json(self, r: httpx.Response) -> dict:
        try:
            j = r.json()
        except Exception:
            raise VFError(f"非 JSON 响应 HTTP {r.status_code}: {r.text[:200]}", r.status_code)
        code = j.get("code")
        if r.status_code >= 400 or code not in (200, None):
            msg = f"{j.get('message') or j.get('detail')} (HTTP {r.status_code})"
            errs = j.get("errors") or []
            if code == 409:
                raise AlreadyRegistered(msg, r.status_code, j)
            if code == 422 and errs and (errs[0].get("loc") or [None, None])[-1] == "email":
                raise EmailRejected(msg, r.status_code, j)
            raise VFError(msg, r.status_code, j)
        return j

    # ---------------- 业务 ----------------
    def register(self, email: str, username: str | None = None,
                 password: str | None = None) -> dict:
        """注册。返回 data：{id, username, email, activation_required, activation_code}"""
        body = {
            "username": username or gen_username(),
            "email": email,
            "password": password or gen_password(),
            "phone": "",
            "company_name": "",
        }
        r = self._c.post("/api/v1/platform/auth/register", json=body)
        j = self._json(r)
        j["_request"] = body
        return j

    def resend_activation(self, email: str) -> dict:
        r = self._c.post("/api/v1/platform/auth/resend-activation", params={"email": email})
        return self._json(r)

    def forgot_password(self, email: str) -> dict:
        r = self._c.post("/api/v1/platform/auth/forgot-password", json={"email": email})
        return self._json(r)

    def reset_password(self, email: str, code: str, new_password: str) -> dict:
        r = self._c.post("/api/v1/platform/auth/reset-password",
                         json={"email": email, "code": code, "new_password": new_password})
        return self._json(r)

    def activate(self, email: str, code: str) -> dict:
        r = self._c.get("/api/v1/platform/auth/activate",
                        params={"email": email, "code": code})
        return self._json(r)

    def login(self, username: str, password: str) -> str:
        """注意：必须 form-urlencoded，JSON 会 422。"""
        r = self._c.post("/api/v1/platform/auth/login",
                         data={"username": username, "password": password})
        j = self._json(r)
        tok = (j.get("data") or {}).get("access_token")
        if not tok:
            raise VFError("登录成功但没拿到 access_token", r.status_code, j)
        return tok

    def me(self, token: str) -> dict:
        r = self._c.get("/api/v1/platform/auth/me",
                        headers={"Authorization": f"Bearer {token}"})
        return self._json(r)["data"]

    def create_key(self, token: str, name: str = "测试") -> dict:
        r = self._c.post("/api/v1/platform/api-keys/", json={"key_name": name},
                         headers={"Authorization": f"Bearer {token}"})
        j = self._json(r)
        return j["data"]           # {id, key_name, api_key, status, ...}

    def list_keys(self, token: str) -> list[dict]:
        r = self._c.get("/api/v1/platform/api-keys/",
                        headers={"Authorization": f"Bearer {token}"})
        return self._json(r).get("data") or []

    def grant_balance(self, token: str) -> int:
        d = self.me(token)
        return int(d.get("grant_balance") or 0)


# --------------------------------------------------------------------------- #
class Registrar:
    """单账号全流程：注册 → 登录 → 等激活码 → 激活 → 确认积分 → 建 Key。"""

    def __init__(self, client: VFClient, key_name: str = "测试",
                 expect_points: int = 5000, password: str = "") -> None:
        self.c = client
        self.key_name = key_name
        self.expect_points = expect_points
        # 统一密码（为空则每个账号随机）
        self.password = (password or "").strip()

    async def arun(self, email: str, mailbox, used_codes: set[str] | None = None,
                   activate_timeout: int = 180, poll: int = 5,
                   grant_timeout: int = 150, on_step=None, on_key=None) -> dict:
        import asyncio

        def emit(step: str, state: str, out: str = "") -> None:
            if on_step:
                try:
                    on_step(step, state, out)
                except Exception:
                    pass

        def fire_key() -> None:
            """Key 一到手立刻回调（落表），不等积分轮询。"""
            if on_key:
                try:
                    on_key(out)
                except Exception:
                    pass

        used_codes = used_codes if used_codes is not None else set()
        out: dict[str, Any] = {"email": email, "ok": False, "msg": ""}

        emit("register", "run", "提交中…")
        # 用户名随机；密码按配置统一（未配则随机生成）
        reg = self.c.register(email, username=gen_username(),
                              password=self.password or gen_password())
        data = reg["data"]
        out.update(username=data["username"], user_id=str(data["id"]),
                   password=reg["_request"]["password"])
        emit("register", "done", f"username={data['username']}")

        # 未激活也能登录，先拿 token
        emit("login", "run", "换取 token…")
        token = self.c.login(data["username"], reg["_request"]["password"])
        out["token"] = token
        emit("login", "done", "access_token ✓")

        # 等激活码（只在邮件里）
        emit("mail", "run", "轮询收件箱…")
        t0 = time.time() - 5
        deadline = time.time() + activate_timeout
        hit = None
        while time.time() < deadline:
            hit = await mailbox.wait_verify(timeout=poll + 8, poll=2,
                                            since=t0, reject=used_codes)
            if hit and hit.raw:
                pair = parse_activation(hit.raw + "\n" + (hit.url or ""))
                if pair and pair[1] not in used_codes:
                    used_codes.add(pair[1])
                    emit("mail", "done", "收到 Account Activation")
                    emit("parse", "done", f"code={pair[1]}")
                    emit("activate", "run", "请求中…")
                    self.c.activate(*pair)
                    # activate 返回 200 不代表真的生效：必须复核 is_active
                    active = False
                    for _try in range(3):
                        try:
                            chk = self.c.login(data["username"], reg["_request"]["password"])
                            active = bool(self.c.me(chk).get("is_active"))
                        except Exception:
                            active = False
                        if active:
                            break
                        await asyncio.sleep(2)
                        try:
                            self.c.activate(*pair)
                        except Exception:
                            pass
                    if active:
                        out["activated"] = True
                        emit("activate", "done", "is_active = true")
                        break
                    emit("activate", "warn", "激活返回200但 is_active=false，继续等下一封")
            await asyncio.sleep(poll)

        if not out.get("activated"):
            emit("mail", "warn", "等邮件超时")
            emit("parse", "warn", "未取到 code")
            emit("activate", "warn", "未激活")
            try:
                key = self.c.create_key(token, self.key_name)
                out.update(api_key=key["api_key"], key_id=str(key.get("id")))
                emit("key", "done", key["api_key"][:30])
                fire_key()
            except Exception:
                emit("key", "fail", "建 Key 失败")
            out["msg"] = "等激活邮件超时：账号+Key 已建，积分未发放"
            return out

        # 先把 Key 建出来锁定（真 Key 只在创建那一刻返回一次）
        token = self.c.login(data["username"], reg["_request"]["password"])
        emit("key", "run", "创建中…")
        key = self.c.create_key(token, self.key_name)
        out.update(token=token, api_key=key["api_key"], key_id=str(key.get("id")))
        emit("key", "done", key["api_key"][:30])
        fire_key()                     # Key 到手 → 立刻落表（不等积分）

        # 积分再异步补：通常 20~30s 到账
        emit("points", "run", "grant_balance 查询…")
        points, me = 0, {}
        deadline = time.time() + grant_timeout
        while time.time() < deadline:
            await asyncio.sleep(4)
            try:
                me = self.c.me(token)
            except Exception:
                continue
            points = int(me.get("grant_balance") or 0)
            if points > 0:
                break

        out["points"] = points
        out["is_active"] = bool(me.get("is_active"))
        out["grant_expiry"] = me.get("grant_expiry_schedule")
        out["ok"] = True                      # Key 已到手即算成功
        out["pending_points"] = points == 0
        out["msg"] = f"积分 {points}" if points else "Key 已建，积分待补"
        emit("points", "done" if points else "warn",
             f"+{points}" if points else "0（延迟未到）")
        return out
