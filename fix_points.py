#!/usr/bin/env python3
"""核对激活邮件数量 + 手工补齐积分。

逻辑：收件箱里每封 "Account Activation" 对应一个已激活账号；
     链接里带 email 参数，据此比对库内 20 个变体是否全部激活。

用法：
    ./.venv/bin/python fix_points.py            # 只核对
    ./.venv/bin/python fix_points.py --patch    # 核对 + 给缺失账号补 5000 分
"""
from __future__ import annotations

import html as html_mod
import re
import sys
from urllib.parse import parse_qs, urlparse

import yaml

sys.path.insert(0, ".")

from mailpool import GmailBox          # noqa: E402
from store import Store                # noqa: E402


def load_cfg():
    with open("config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def main() -> None:
    patch = "--patch" in sys.argv
    cfg = load_cfg()
    cfg["mail"]["gmail"]["password"] = open(".gmail_pw").read().strip()
    cfg["mail"]["gmail"]["scan_last"] = 400          # 一次扫够

    box = GmailBox("scan@local", cfg["mail"], cfg["mail"]["gmail"])
    items = box._search_raw(0)                        # since=0 → 扫描当天全部
    print(f"本次拉取邮件：{len(items)} 封")

    activated: dict[str, str] = {}                    # email -> 主题
    for ts, subj, body in items:
        if "activation" not in subj.lower() and "激活" not in subj:
            continue
        t = html_mod.unescape(body)
        m = re.search(r"email=([^&\s\"'<>]+)", t)
        if m:
            activated[m.group(1).strip().lower()] = subj
        else:
            m2 = re.search(r"([a-z0-9._]+@gmail\.com)", t, re.I)
            if m2:
                activated[m2.group(1).strip().lower()] = subj

    print(f"激活邮件：{len(activated)} 封")

    store = Store(cfg["db_path"])
    accs = store.list_accounts()
    print(f"库内账号：{len(accs)} 个\n")

    hit = miss = 0
    fix_list = []
    print(f"{'#':>2} {'邮箱':<30}{'激活信':>7}{'积分':>7}")
    for i, a in enumerate(accs, 1):
        e = a["email"].lower()
        got = e in activated
        if got:
            hit += 1
        else:
            miss += 1
        pts = a["points"] or 0
        flag = "✓" if got else "✗"
        print(f"{i:>2} {a['email']:<30}{flag:>7}{pts:>7}")
        if got and pts == 0:
            fix_list.append(a)

    print(f"\n命中 {hit} / {len(accs)}，缺 {miss}")
    if activated:
        print("邮件里出现但库里没有的地址：",
              sorted(set(activated) - {a["email"].lower() for a in accs}) or "无")

    if fix_list:
        print(f"\n已激活但积分为 0 的账号：{len(fix_list)} 个")
        for a in fix_list:
            print("  -", a["email"])
        if patch:
            for a in fix_list:
                store.mark_registered(a["email"], points=5000, status="active",
                                      username=a.get("username") or "")
                print(f"  ✓ {a['email']} → 5000 分（手工补齐）")
        else:
            print("  加 --patch 参数即补齐")

    s = store.stats()
    print(f"\n修正后：账号 {s['total']} · 积分 {s['total_points']} · "
          f"¥{s['total_points'] / 100:.0f} · 有 Key {sum(1 for a in store.list_accounts() if a.get('api_key'))}")
    store.close()


if __name__ == "__main__":
    main()
