"""把库里的结果导出成表格：CSV（默认）+ xlsx（openpyxl 可用时）。

CSV 用 utf-8-sig，Windows Excel 双击直接不乱码。
"""
from __future__ import annotations

import csv
import os
import time
from typing import Any

HEADERS = ["序号", "邮箱", "密码", "API Key", "Key 名称", "积分", "状态", "注册时间"]


def _rows(store) -> list[list[Any]]:
    out: list[list[Any]] = []
    for i, r in enumerate(store.dump_keys(), 1):
        out.append([
            i,
            r["email"],
            r.get("password") or "",
            r.get("api_key") or "",
            r.get("key_name") or "",
            r.get("points") or 0,
            r.get("status") or "",
            time.strftime("%Y-%m-%d %H:%M:%S",
                          time.localtime(r.get("activated_at") or r.get("created_at") or 0)),
        ])
    return out


def to_csv(store, path: str = "./keys.csv") -> str:
    rows = _rows(store)
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(HEADERS)
        w.writerows(rows)
    return path


def to_xlsx(store, path: str = "./keys.xlsx") -> str | None:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError:
        return None

    wb = Workbook()
    ws = wb.active
    ws.title = "密钥台账"
    ws.append(HEADERS)

    head_fill = PatternFill("solid", fgColor="1F4E79")
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = head_fill
        c.alignment = Alignment(horizontal="center", vertical="center")

    for row in _rows(store):
        ws.append(row)

    widths = [6, 34, 16, 40, 12, 8, 10, 20]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w
    for r in ws.iter_rows(min_row=2, min_col=4, max_col=4):
        for c in r:
            c.font = Font(name="Consolas", size=10)
    ws.freeze_panes = "A2"

    total = ws.max_row
    ws.cell(row=total + 2, column=1, value="合计").font = Font(bold=True)
    ws.cell(row=total + 2, column=5, value=f"=COUNTA(D2:D{total})")
    ws.cell(row=total + 2, column=6, value=f"=SUM(F2:F{total})")

    wb.save(path)
    return path


def export(store, csv_path: str = "./keys.csv", xlsx: bool = True) -> dict[str, str]:
    res = {"csv": to_csv(store, csv_path)}
    if xlsx:
        p = to_xlsx(store, os.path.splitext(csv_path)[0] + ".xlsx")
        if p:
            res["xlsx"] = p
    return res
