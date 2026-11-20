"""检修许可的 SQLite 持久化存储。

设计要点
--------
- 单表单行一条申请，申请号为主键，状态仅有 ``approved`` / ``closed``。
- 被拒申请不落库；已结单记录永久保留（同号重试只回显，不重新占用链路）。
- 写操作走 ``BEGIN IMMEDIATE`` 事务：先抢库级写锁再做连通性评估与写入，
  多进程 / 多线程下申请天然串行化，且“评估通过 → 落盘”在同一事务内，
  只有提交成功后才向调用方返回获批 / 结单；写入失败事务回滚，原状态不变。
- 进程内再叠加一把 ``threading.RLock``，让同进程并发请求直接排队，
  避免与 SQLite busy 重试纠缠；跨进程互信由 SQLite 写锁保证。
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "maintenance.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS permits (
    application_id TEXT PRIMARY KEY,
    status         TEXT NOT NULL CHECK (status IN ('approved', 'closed')),
    links_json     TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    closed_at      TEXT
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class PermitStore:
    """线程安全、可跨进程互斥的许可存储。"""

    def __init__(self, db_path: str | os.PathLike[str] | None = None, busy_timeout_ms: int = 30000) -> None:
        self.db_path = Path(db_path) if db_path is not None else Path(
            os.environ.get("MAINT_DB_PATH", DEFAULT_DB_PATH)
        )
        self._lock = threading.RLock()
        self._busy_timeout_ms = busy_timeout_ms
        self._conn = self._connect()
        self._ensure_schema()

    # ------------------------------------------------------------------ 基础
    def _connect(self) -> sqlite3.Connection:
        if self.db_path.parent != Path("."):
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=self._busy_timeout_ms / 1000.0,
            isolation_level=None,  # 关闭隐式事务，事务边界完全由我们控制
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout_ms)}")
        # journal_mode=WAL 需要独占锁且不遵守 busy_timeout，并发首启时会立即
        # 抛 SQLITE_BUSY；这里显式重试，等先到的连接完成 WAL 初始化。
        self._enable_wal_with_retry(conn)
        conn.execute("PRAGMA synchronous = FULL")
        return conn

    def _enable_wal_with_retry(self, conn: sqlite3.Connection) -> None:
        deadline = time.monotonic() + self._busy_timeout_ms / 1000.0
        while True:
            try:
                mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                if str(mode).lower() != "wal":
                    raise sqlite3.OperationalError(f"无法启用 WAL 模式，当前 journal_mode={mode}")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)

    def _ensure_schema(self) -> None:
        # 建表语句本身是 IF NOT EXISTS 的 DDL，置于写事务中；并发首启时后到者
        # 在 BEGIN IMMEDIATE 处按 busy_timeout 等待，不会与先到者冲突。
        with self._lock, self.transaction() as conn:
            conn.execute(SCHEMA)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """打开 ``BEGIN IMMEDIATE`` 写事务并交出连接。

        服务层在该事务内完成“读已批准链路 → 连通性评估 → 插入 / 更新”，
        保证检查与落盘对其它进程也是原子的：后到者会阻塞在写锁上，
        拿到锁后看到的是前一个提交后的最新快照，杜绝陈旧评估写入。
        """
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.rollback()
            raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ 读取
    def get(self, application_id: str, conn: sqlite3.Connection | None = None) -> sqlite3.Row | None:
        sql = (
            "SELECT application_id, status, links_json, created_at, closed_at "
            "FROM permits WHERE application_id = ?"
        )
        params = (application_id,)
        if conn is not None:
            return conn.execute(sql, params).fetchone()
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def list_all(
        self, status: str | None = None, conn: sqlite3.Connection | None = None
    ) -> list[sqlite3.Row]:
        if status is None:
            sql = (
                "SELECT application_id, status, links_json, created_at, closed_at "
                "FROM permits ORDER BY application_id"
            )
            params: tuple = ()
        else:
            sql = (
                "SELECT application_id, status, links_json, created_at, closed_at "
                "FROM permits WHERE status = ? ORDER BY application_id"
            )
            params = (status,)
        if conn is not None:
            return list(conn.execute(sql, params).fetchall())
        with self._lock:
            return list(self._conn.execute(sql, params).fetchall())

    def approved_links(self, conn: sqlite3.Connection | None = None) -> set[tuple[str, str]]:
        """汇总所有未结单（approved）许可占用的链路。"""
        import json

        occupied: set[tuple[str, str]] = set()
        for row in self.list_all(status="approved", conn=conn):
            for a, b in json.loads(row["links_json"]):
                occupied.add((a, b))
        return occupied

    # ------------------------------------------------------------------ 写入
    def insert_approved(
        self,
        application_id: str,
        links: list[tuple[str, str]],
        created_at: str,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        """插入一条 approved 记录。主键冲突 / 落盘失败会抛异常并回滚。

        传入外部事务连接 ``conn`` 时不再自行开关事务，由调用方保证
        “评估 → 插入”处于同一个 ``BEGIN IMMEDIATE`` 事务内。
        """
        import json

        payload = (application_id, json.dumps(links, ensure_ascii=False), created_at)
        if conn is not None:
            conn.execute(
                "INSERT INTO permits (application_id, status, links_json, created_at, closed_at) "
                "VALUES (?, 'approved', ?, ?, NULL)",
                payload,
            )
            return
        with self._lock, self.transaction() as own_conn:
            own_conn.execute(
                "INSERT INTO permits (application_id, status, links_json, created_at, closed_at) "
                "VALUES (?, 'approved', ?, ?, NULL)",
                payload,
            )

    def mark_closed(
        self, application_id: str, closed_at: str, conn: sqlite3.Connection | None = None
    ) -> None:
        """把 approved 记录结单；记录不存在或已结单抛出 :class:`_NoOpenPermit`。

        支持外部事务连接，语义同 :meth:`insert_approved`。
        """
        statement = (
            "UPDATE permits SET status = 'closed', closed_at = ? "
            "WHERE application_id = ? AND status = 'approved'"
        )
        params = (closed_at, application_id)
        if conn is not None:
            cur = conn.execute(statement, params)
            if cur.rowcount != 1:
                raise _NoOpenPermit(application_id)
            return
        with self._lock, self.transaction() as own_conn:
            cur = own_conn.execute(statement, params)
            if cur.rowcount != 1:
                # 触发回滚，保持事务语义干净（状态本身未被改变）
                raise _NoOpenPermit(application_id)

    @property
    def lock(self) -> threading.RLock:
        """服务层在“评估 + 写入”整段期间持有，配合 BEGIN IMMEDIATE 双保险。"""
        return self._lock


class _NoOpenPermit(Exception):
    """内部异常：目标申请不存在或已结单，UPDATE 未命中。"""
