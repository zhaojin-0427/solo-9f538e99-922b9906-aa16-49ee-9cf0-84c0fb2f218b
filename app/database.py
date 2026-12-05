"""SQLite 连接、安全校验与单语句事务执行。"""
from __future__ import annotations

import re
import shutil
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .constants import (
    ALLOWED_ACTIONS,
    FORBIDDEN_KEYWORDS,
    MAX_SELECT_ROWS,
    SCHEMA_SQL,
    SEED_SQL,
    TABLES,
)


class SQLError(Exception):
    """用户 SQL 校验或执行失败（可安全展示给用户）。"""


# ---------------------------------------------------------------------------
# 连接
# ---------------------------------------------------------------------------
def connect(path: str | Path, *, authorizer: bool = False,
            cross_thread: bool = False) -> sqlite3.Connection:
    """打开一个 sqlite 连接。

    cross_thread=True 时允许连接在不同 Flask 工作线程间复用
    （演练连接随演练会话长期保存在进程内，由会话锁串行化访问）。
    固定使用 WAL 日志模式：读写不互斥，且每个读事务持有一致性快照，
    这是事务演练演示的基础。
    """
    conn = sqlite3.connect(
        str(path), timeout=30, isolation_level=None,
        check_same_thread=not cross_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    if authorizer:
        conn.set_authorizer(_authorizer)
    return conn


# ---------------------------------------------------------------------------
# 授权器：只允许访问三张样例表
# ---------------------------------------------------------------------------
_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_INSERT,
    sqlite3.SQLITE_UPDATE,
    sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_TRANSACTION,
}


def _authorizer(action: int, arg1: str | None, arg2: str | None,
                db_name: str | None, trigger: str | None) -> int:
    if action in _ALLOWED_ACTIONS:
        # READ/INSERT/UPDATE/DELETE 会给出表名
        if action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_INSERT,
                      sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
            if arg1 not in TABLES:
                # sqlite3 会把回调内抛出的 Python 异常重新包成原生
                # DatabaseError，因此这里返回 DENY，由执行处统一捕获
                # 并转成可展示的 SQLError
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    # 函数调用：只放行确定性的普通函数（随机类已在关键字层拦截）
    if action == sqlite3.SQLITE_FUNCTION:
        return sqlite3.SQLITE_OK
    # 其余动作（含 sqlite_master 读取、PRAGMA、ATTACH、DDL 等）一律拒绝
    return sqlite3.SQLITE_DENY


# ---------------------------------------------------------------------------
# 语句校验
# ---------------------------------------------------------------------------
_WORD_RE = re.compile(r"[a-z_]+")


def validate_sql(sql: str) -> str:
    """返回规范化后的语句，或抛 SQLError。"""
    if not sql or not sql.strip():
        raise SQLError("语句为空。")
    stripped = sql.strip().rstrip(";").strip()
    if not stripped:
        raise SQLError("语句为空。")
    # 只允许单条语句：sqlite3 的 complete 不挡多条，直接按分号粗判
    # （演示场景不支持字符串字面量内的分号写法，简单可靠）
    if ";" in stripped:
        raise SQLError("只允许执行单条语句，检测到多个语句。")
    lowered = stripped.lower()
    head = _WORD_RE.match(lowered)
    if not head or head.group() not in ("select", "insert", "update", "delete"):
        raise SQLError(
            "只接受单条 SELECT / INSERT / UPDATE / DELETE，"
            f"当前语句开头为: {head.group() if head else '?'}")
    for kw in FORBIDDEN_KEYWORDS:
        if re.search(rf"(?<![a-z0-9_]){re.escape(kw)}(?![a-z0-9_])", lowered):
            raise SQLError(f"语句包含不允许的关键字/函数: {kw.upper()}")
    return stripped


def validate_writer_sql(sql: str) -> str:
    """演练 A 连接：只接受单条 INSERT / UPDATE / DELETE（事务由外层显式控制）。"""
    safe_sql = validate_sql(sql)
    action = safe_sql.split(None, 1)[0].upper()
    if action == "SELECT":
        raise SQLError("A 连接负责写操作，请执行 INSERT / UPDATE / DELETE；查询请交给 B 连接。")
    return safe_sql


def validate_reader_sql(sql: str) -> str:
    """演练 B 连接：只接受单条 SELECT。"""
    safe_sql = validate_sql(sql)
    action = safe_sql.split(None, 1)[0].upper()
    if action != "SELECT":
        raise SQLError("B 连接只读，只允许执行 SELECT 查询。")
    return safe_sql


def run_select(conn: sqlite3.Connection, sql: str) -> QueryResult:
    """在当前连接（可能正处于读事务中）执行一条 SELECT，结果上限 500 行。"""
    safe_sql = validate_reader_sql(sql)
    try:
        cur = conn.execute(safe_sql)
    except sqlite3.Error as exc:
        # 授权器 DENY、约束/锁等底层错误统一转成可展示的受控错误
        raise SQLError(f"查询执行失败：{exc}") from exc
    fetched = cur.fetchmany(MAX_SELECT_ROWS + 1)
    truncated = len(fetched) > MAX_SELECT_ROWS
    fetched = fetched[:MAX_SELECT_ROWS]
    columns = [d[0] for d in cur.description] if cur.description else []
    return QueryResult(
        columns=columns,
        rows=[list(r) for r in fetched],
        row_count=len(fetched),
        truncated=truncated,
    )


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool = False

    def to_jsonable(self) -> dict:
        return {
            "columns": self.columns,
            "rows": self.rows,
            "row_count": self.row_count,
            "truncated": self.truncated,
        }


@dataclass
class ExecOutcome:
    action: str
    changes: int = 0
    query: QueryResult | None = None


def execute_statement(conn: sqlite3.Connection, sql: str) -> ExecOutcome:
    """在显式事务中执行一条已校验语句。

    调用方负责 try/except：任何异常都意味着事务回滚，库文件不留部分变更。
    """
    safe_sql = validate_sql(sql)
    action = safe_sql.split(None, 1)[0].upper()
    conn.execute("BEGIN IMMEDIATE;")
    try:
        cur = conn.execute(safe_sql)
        if action == "SELECT":
            fetched = cur.fetchmany(MAX_SELECT_ROWS + 1)
            truncated = len(fetched) > MAX_SELECT_ROWS
            fetched = fetched[:MAX_SELECT_ROWS]
            columns = [d[0] for d in cur.description] if cur.description else []
            result = QueryResult(
                columns=columns,
                rows=[list(r) for r in fetched],
                row_count=len(fetched),
                truncated=truncated,
            )
            conn.execute("COMMIT;")
            return ExecOutcome(action=action, query=result)
        changed = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
        conn.execute("COMMIT;")
        return ExecOutcome(action=action, changes=changed)
    except SQLError:
        # 校验类 / 授权器抛出的受控异常：回滚后原样上抛
        conn.execute("ROLLBACK;")
        raise
    except sqlite3.Error as exc:
        # 约束冲突等底层错误：整句回滚，转成可展示的受控错误
        conn.execute("ROLLBACK;")
        raise SQLError(f"SQL 执行失败（已回滚，不留部分变更）：{exc}") from exc
    except Exception:
        conn.execute("ROLLBACK;")
        raise


# ---------------------------------------------------------------------------
# 快照与初始化
# ---------------------------------------------------------------------------
def copy_db(src: str | Path, dst: str | Path) -> int:
    """一致性复制一个 sqlite 库（含 wal 落盘），返回目标文件字节数。"""
    src = Path(src)
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    # 用 sqlite backup API，保证 WAL 内容合并进单一文件
    src_conn = sqlite3.connect(str(src))
    try:
        dst_conn = sqlite3.connect(str(dst))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    return dst.stat().st_size


def init_sample_db(path: str | Path) -> None:
    """创建样例库（表 + 初始数据），开启外键。"""
    path = Path(path)
    if path.exists():
        path.unlink()
    conn = connect(path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.executescript(SEED_SQL)
    finally:
        conn.close()


def dump_tables(conn: sqlite3.Connection) -> dict[str, QueryResult]:
    """读取三张表的当前全部数据（回看节点用）。"""
    out: dict[str, QueryResult] = {}
    for table in TABLES:
        cur = conn.execute(f"SELECT * FROM {table}")
        columns = [d[0] for d in cur.description]
        rows = [list(r) for r in cur.fetchall()]
        out[table] = QueryResult(columns=columns, rows=rows, row_count=len(rows))
    return out
