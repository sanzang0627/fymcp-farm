"""邮箱地址归一化 + 可用性判定。

平台对邮箱做「去点 + 去 +tag + 转小写」的归一化查重（2026-12-24 实测）：
  san.zang.0627@gmail.com        → sanzang0627@gmail.com  409 已存在
  sanzang0627+xxx@gmail.com      → sanzang0627@gmail.com  409 已存在
  SanZang0627@gmail.com          → sanzang0627@gmail.com  409 已存在

所以本地去重也必须用归一化形式，否则会一直撞 409。
"""
from __future__ import annotations

import re

TEMP_DOMAINS = {
    "guerrillamail.com", "guerrillamailblock.com", "sharklasers.com",
    "grr.la", "spam4.me", "pokemail.net", "mail.tm", "mail.gw",
    "10minutemail.com", "tempmail.org", "tempmail.lol", "1secmail.com",
    "dropmail.me", "yopmail.com",
}


def normalize(email: str) -> str:
    """归一化：小写、去 local 里的点和 +tag。"""
    email = (email or "").strip()
    if "@" not in email:
        return email.lower()
    local, _, domain = email.partition("@")
    local = local.split("+", 1)[0].replace(".", "")
    return f"{local.lower()}@{domain.lower()}"


def domain_of(email: str) -> str:
    return email.rpartition("@")[2].lower()


def is_disposable(email: str) -> bool:
    return domain_of(email) in TEMP_DOMAINS


def looks_valid(email: str) -> bool:
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", email.strip(), re.I))
