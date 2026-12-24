"""账号 / 凭证 / 积分 的持久化层（SQLite 单文件 + 线程锁）。

一次注册的完整记录：变体邮箱 → 密码 → 会话 token → 名为「测试」的 API Key → 积分 → 状态。
这张表既是去重依据（不重复注册同一个变体），也是最终要"记录到表格"的数据源。
"""
from __future__ import annotations

import sqlite3
import threading
import time
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    email        TEXT UNIQUE NOT NULL,
    password     TEXT,
    token        TEXT,                       -- 会话级 token（有的站有）
    api_key      TEXT,                       -- 真正要用的那个 Key
    key_name     TEXT,                       -- 建 Key 时填的名称，如「测试」
    points       INTEGER DEFAULT 0,          -- 该账号赠送积分
    points_used  INTEGER DEFAULT 0,
    status       TEXT DEFAULT 'pending',     -- pending|active|exhausted|banned|failed
    created_at   INTEGER,
    activated_at INTEGER DEFAULT 0,
    last_used    INTEGER DEFAULT 0,
    note         TEXT
);
CREATE TABLE IF NOT EXISTS usage_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  INTEGER,
    ts          INTEGER,
    tool        TEXT,
    ok          INTEGER,
    http_status INTEGER,
    msg         TEXT
);
CREATE INDEX IF NOT EXISTS idx_acc_status ON accounts(status);
CREATE INDEX IF NOT EXISTS idx_log_acc ON usage_log(account_id);
"""

# 老库升级用：列不存在就补上
MIGRATIONS: dict[str, str] = {
    "api_key": "ALTER TABLE accounts ADD COLUMN api_key TEXT",
    "key_name": "ALTER TABLE accounts ADD COLUMN key_name TEXT",
    "points": "ALTER TABLE accounts ADD COLUMN points INTEGER DEFAULT 0",
    "points_used": "ALTER TABLE accounts ADD COLUMN points_used INTEGER DEFAULT 0",
    "username": "ALTER TABLE accounts ADD COLUMN username TEXT",
}


class Store:
    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(accounts)")}
        for col, sql in MIGRATIONS.items():
            if col not in cols:
                self._conn.execute(sql)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------------- 写入 ----------------
    def upsert_pending(self, email: str, password: str) -> int:
        with self._lock:
            self._conn.execute(
                """INSERT INTO accounts (email, password, status, created_at)
                   VALUES (?, ?, 'pending', ?)
                   ON CONFLICT(email) DO UPDATE SET password=excluded.password""",
                (email, password, int(time.time())),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT id FROM accounts WHERE email=?", (email,)).fetchone()
            return int(row["id"])

    def mark_registered(self, email: str, token: str | None = None,
                        api_key: str | None = None, key_name: str = "",
                        points: int = 0, status: str = "active",
                        username: str = "") -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE accounts
                      SET token=COALESCE(?, token),
                          api_key=COALESCE(?, api_key),
                          key_name=CASE WHEN ?<>'' THEN ? ELSE key_name END,
                          points=CASE WHEN ?>0 THEN ? ELSE points END,
                          username=CASE WHEN ?<>'' THEN ? ELSE username END,
                          status=?,
                          activated_at=CASE WHEN activated_at=0 THEN ? ELSE activated_at END
                    WHERE email=?""",
                (token, api_key, key_name, key_name, points, points,
                 username, username, status, int(time.time()), email),
            )
            self._conn.commit()

    def mark_status(self, account_id: int, status: str, note: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE accounts SET status=?, note=? WHERE id=?",
                (status, note[:500], account_id),
            )
            self._conn.commit()

    # ---------------- 调度 ----------------
    def pick(self, exclude: Iterable[int] = ()) -> dict[str, Any] | None:
        """active + 有凭证 + 积分未耗尽 + 最久未用。"""
        ex = list(exclude)
        sql = """
            SELECT * FROM accounts
             WHERE status='active'
               AND (api_key IS NOT NULL OR token IS NOT NULL)
               AND (points <= 0 OR points_used < points)
        """
        args: list[Any] = []
        if ex:
            sql += " AND id NOT IN (%s)" % ",".join("?" * len(ex))
            args.extend(ex)
        sql += " ORDER BY last_used ASC, id ASC LIMIT 1"
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def consume(self, account_id: int, tool: str, ok: int = 1,
                http_status: int = 200, msg: str = "", cost: int = 1) -> None:
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                "UPDATE accounts SET points_used=points_used+?, last_used=? WHERE id=?",
                (cost, now, account_id),
            )
            self._conn.execute(
                "INSERT INTO usage_log (account_id, ts, tool, ok, http_status, msg) VALUES (?,?,?,?,?,?)",
                (account_id, now, tool, ok, http_status, msg[:300]),
            )
            self._conn.execute(
                """UPDATE accounts SET status='exhausted'
                    WHERE id=? AND points > 0 AND points_used >= points""",
                (account_id,),
            )
            self._conn.commit()

    # ---------------- 查询 ----------------
    def stats(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) n, SUM(points_used) used, SUM(points) pts "
                "FROM accounts GROUP BY status"
            ).fetchall()
            total = self._conn.execute(
                "SELECT COUNT(*) c, COALESCE(SUM(points),0) p, "
                "COALESCE(SUM(points_used),0) u FROM accounts"
            ).fetchone()
        return {
            "total": total["c"],
            "total_points": total["p"],
            "total_used": total["u"],
            "by_status": {r["status"]: {"count": r["n"], "points": r["pts"] or 0,
                                        "used": r["used"] or 0} for r in rows},
        }

    def list_accounts(self, status: str | None = None) -> list[dict[str, Any]]:
        sql = ("SELECT id, email, username, status, points, points_used, password, token, "
               "api_key, key_name, created_at FROM accounts")
        args: list[Any] = []
        if status:
            sql += " WHERE status=?"
            args.append(status)
        sql += " ORDER BY id"
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def existing_emails(self) -> list[str]:
        with self._lock:
            return [r["email"] for r in
                    self._conn.execute("SELECT email FROM accounts").fetchall()]

    def domain_count_since(self, domain: str, since_ts: float) -> int:
        """某邮箱域名在 since_ts 之后注册的账号数（用于同域名每日上限）。"""
        with self._lock:
            r = self._conn.execute(
                "SELECT COUNT(*) c FROM accounts "
                "WHERE lower(email) LIKE ? AND created_at >= ?",
                (f"%@{domain.lower()}", int(since_ts)),
            ).fetchone()
        return int(r["c"]) if r else 0

    def dump_keys(self) -> list[dict[str, Any]]:
        """导出表格用的行：只取拿到 Key 的账号。"""
        with self._lock:
            rows = self._conn.execute(
                """SELECT id, email, password, api_key, key_name, points, status,
                          created_at, activated_at
                     FROM accounts
                    WHERE api_key IS NOT NULL AND api_key <> ''
                    ORDER BY id"""
            ).fetchall()
        return [dict(r) for r in rows]

    def tokens_for_pool(self) -> list[tuple[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT email, COALESCE(api_key, token) cred FROM accounts
                    WHERE status='active' AND COALESCE(api_key, token) IS NOT NULL
                    ORDER BY id"""
            ).fetchall()
        return [(r["email"], r["cred"]) for r in rows]
