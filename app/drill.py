"""事务演练会话：A、B 两个真实 SQLite 连接共享同一个练习库。

教学目标（依赖 SQLite WAL 模式的快照隔离）：

* A 连接以 ``BEGIN IMMEDIATE`` 开启写事务，逐条执行选课表的
  INSERT / UPDATE / DELETE，最后 COMMIT 或 ROLLBACK；
* B 连接可以直接用单条 SELECT（自动提交，每次读到最新已提交数据），
  也可以 ``BEGIN`` 开启一个读事务并在其中反复查询——读事务持有
  首次查询时刻的一致性快照，期间即使 A 已提交，B 仍看到旧名单，
  直到 B 结束读事务后重查才看到新名单；
* A 未提交时，B 的任何查询都只能看到提交前的名单；
* A 回滚后，B 结束读事务再查，看到的是最后一次提交的名单。

连接对象随演练会话保存在进程内（``check_same_thread=False``），
所有访问由本对象的 RLock 串行化，配合 gunicorn 单 worker 多线程部署。
"""
from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

from .database import (
    SQLError,
    QueryResult,
    connect,
    run_select,
    validate_reader_sql,
    validate_writer_sql,
)

# B 一键查看选课名单用的固定查询
ROSTER_SQL = "SELECT sno, cno, score FROM enrollment ORDER BY sno, cno"


@dataclass
class SessionState:
    a_in_tx: bool
    b_in_tx: bool


class DrillSession:
    """一次进行中的演练对应的两个长连接。"""

    def __init__(self, db_path: str | Path, *, with_authorizer: bool = True) -> None:
        self.db_path = Path(db_path)
        # A、B 是两个独立的真实 sqlite 连接，指向同一个练习库文件
        self.conn_a = connect(self.db_path, authorizer=with_authorizer,
                              cross_thread=True)
        self.conn_b = connect(self.db_path, authorizer=with_authorizer,
                              cross_thread=True)
        self.lock = threading.RLock()
        self.a_in_tx = False
        self.b_in_tx = False

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def state(self) -> SessionState:
        with self.lock:
            return SessionState(self.a_in_tx, self.b_in_tx)

    def close(self) -> None:
        """关闭两个连接；未提交事务由 sqlite 在连接关闭时自动回滚。"""
        with self.lock:
            for conn in (self.conn_a, self.conn_b):
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self.a_in_tx = False
            self.b_in_tx = False

    # ------------------------------------------------------------------
    # A 连接：写事务
    # ------------------------------------------------------------------
    def a_begin(self) -> None:
        with self.lock:
            if self.a_in_tx:
                raise SQLError("A 的写事务已经开启，请先提交或回滚。")
            # IMMEDIATE 立即取得保留锁，语义清晰；WAL 下不阻塞 B 的读
            self.conn_a.execute("BEGIN IMMEDIATE;")
            self.a_in_tx = True

    def a_execute(self, sql: str) -> int:
        """在 A 的写事务内执行一条写语句，返回影响行数。

        语句本身的约束错误只让该语句失败，事务保持开启，
        可继续写下一条或手动回滚——这正是多语句事务教学的一部分。
        """
        with self.lock:
            if not self.a_in_tx:
                raise SQLError("A 还没有开启写事务，请先点击「开启写事务」。")
            safe_sql = validate_writer_sql(sql)
            try:
                cur = self.conn_a.execute(safe_sql)
            except sqlite3.Error as exc:
                # 单条语句失败：不替老师结束事务，留给课堂决定续写还是回滚
                raise SQLError(f"语句执行失败（事务仍开启，可续写或回滚）：{exc}") from exc
            return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0

    def a_commit(self) -> None:
        with self.lock:
            if not self.a_in_tx:
                raise SQLError("A 当前没有开启中的写事务。")
            self.conn_a.execute("COMMIT;")
            self.a_in_tx = False

    def a_rollback(self) -> None:
        with self.lock:
            if not self.a_in_tx:
                raise SQLError("A 当前没有开启中的写事务。")
            self.conn_a.execute("ROLLBACK;")
            self.a_in_tx = False

    # ------------------------------------------------------------------
    # B 连接：只读
    # ------------------------------------------------------------------
    def b_begin_read(self) -> None:
        with self.lock:
            if self.b_in_tx:
                raise SQLError("B 的读事务已经开启，请先结束后再开新的。")
            # 普通 BEGIN：延迟事务，首次 SELECT 时取得当前快照
            self.conn_b.execute("BEGIN;")
            self.b_in_tx = True

    def b_end_read(self) -> None:
        with self.lock:
            if not self.b_in_tx:
                raise SQLError("B 当前没有开启中的读事务。")
            self.conn_b.execute("COMMIT;")
            self.b_in_tx = False

    def b_query(self, sql: str) -> QueryResult:
        """B 执行 SELECT。

        读事务开启中：在事务快照内执行（反复查都拿到同一份名单）；
        未开启：自动提交模式下执行，读到最新已提交数据。
        """
        with self.lock:
            validate_reader_sql(sql)  # 提前给出一致的受控错误
            return run_select(self.conn_b, sql)

    def b_roster(self) -> QueryResult:
        """一键查看选课名单（走 B 连接，遵循同样的快照规则）。"""
        with self.lock:
            return run_select(self.conn_b, ROSTER_SQL)

    # ------------------------------------------------------------------
    # 最新已提交数据：用独立短连接（不占用 A/B 的事务状态）
    # ------------------------------------------------------------------
    def latest_tables(self) -> dict[str, QueryResult]:
        from .database import dump_tables
        with self.lock:
            conn = connect(self.db_path)
            try:
                return dump_tables(conn)
            finally:
                conn.close()
