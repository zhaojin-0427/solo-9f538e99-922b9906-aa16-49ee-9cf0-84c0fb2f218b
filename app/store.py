"""元数据存储：分支、步骤、事件、讲义；分叉重放与统计。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from .constants import (
    META_DB,
    SEED_DB,
    SNAPSHOTS_DIR,
    BRANCHES_DIR,
    PRACTICE_DIR,
    TABLES,
    data_dir,
)
from .database import (
    SQLError,
    QueryResult,
    connect,
    copy_db,
    dump_tables,
    execute_statement,
    init_sample_db,
)
from .drill import ROSTER_SQL, DrillSession

META_SCHEMA = """
CREATE TABLE IF NOT EXISTS branches (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    parent_branch_id TEXT,
    fork_from_seq INTEGER,
    source_rerun_count INTEGER NOT NULL DEFAULT 0,
    replay_verified INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS steps (
    id TEXT PRIMARY KEY,
    branch_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    action TEXT NOT NULL,
    sql TEXT NOT NULL,
    changes INTEGER NOT NULL DEFAULT 0,
    query_json TEXT,
    snapshot_path TEXT NOT NULL,
    snapshot_bytes INTEGER NOT NULL,
    origin TEXT NOT NULL DEFAULT 'live',
    created_at REAL NOT NULL,
    UNIQUE (branch_id, seq)
);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    branch_id TEXT,
    step_id TEXT,
    statements_rerun INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS handouts (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS handout_items (
    id TEXT PRIMARY KEY,
    handout_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    branch_id TEXT NOT NULL,
    branch_name TEXT NOT NULL,
    step_seq INTEGER NOT NULL,
    sql TEXT NOT NULL,
    query_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS drills (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    origin_branch_id TEXT NOT NULL,
    origin_seq INTEGER NOT NULL,
    db_path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    interrupted INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    finished_at REAL
);
CREATE TABLE IF NOT EXISTS drill_actions (
    id TEXT PRIMARY KEY,
    drill_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    kind TEXT NOT NULL,
    sql TEXT NOT NULL DEFAULT '',
    ok INTEGER NOT NULL DEFAULT 1,
    changes INTEGER NOT NULL DEFAULT 0,
    query_json TEXT,
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    UNIQUE (drill_id, seq)
);
"""


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class Store:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.root = data_dir()
        self.meta_path = self.root / META_DB
        self.seed_path = self.root / SEED_DB
        self.branches_dir = self.root / BRANCHES_DIR
        self.snapshots_dir = self.root / SNAPSHOTS_DIR
        self.practice_dir = self.root / PRACTICE_DIR
        # 进行中的演练：drill_id -> DrillSession（仅进程内，重启后按元数据恢复）
        self.sessions: dict[str, DrillSession] = {}
        self.branches_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self.practice_dir.mkdir(parents=True, exist_ok=True)
        self._init_meta()
        self._init_seed_and_main_branch()
        self._recover_drills()

    # ------------------------------------------------------------------
    # 初始化
    # ------------------------------------------------------------------
    def _meta_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.meta_path), timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_meta(self) -> None:
        conn = self._meta_conn()
        try:
            conn.executescript(META_SCHEMA)
        finally:
            conn.close()

    def _init_seed_and_main_branch(self) -> None:
        """首次启动时建样例库与主分支（幂等）。"""
        with self.lock:
            if not self.seed_path.exists():
                init_sample_db(self.seed_path)
            conn = self._meta_conn()
            try:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM branches").fetchone()
                if row["n"] == 0:
                    bid = _new_id("br")
                    now = time.time()
                    conn.execute(
                        "INSERT INTO branches (id, name, parent_branch_id, "
                        "fork_from_seq, created_at) VALUES (?, ?, NULL, NULL, ?)",
                        (bid, "主分支", now))
                    # 主分支工作库 = 样例库副本
                    working = self._branch_db(bid)
                    copy_db(self.seed_path, working)
                    # 初始节点快照（seq=0）
                    snap = self._snapshot_path(bid, 0)
                    size = copy_db(self.seed_path, snap)
                    conn.execute(
                        "INSERT INTO steps (id, branch_id, seq, action, sql, "
                        "snapshot_path, snapshot_bytes, origin, created_at) "
                        "VALUES (?, ?, 0, 'INIT', '', ?, ?, 'seed', ?)",
                        (_new_id("st"), bid, str(snap), size, now))
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # 路径
    # ------------------------------------------------------------------
    def _branch_db(self, branch_id: str) -> Path:
        return self.branches_dir / f"{branch_id}.sqlite3"

    def _snapshot_path(self, branch_id: str, seq: int) -> Path:
        d = self.snapshots_dir / branch_id
        d.mkdir(parents=True, exist_ok=True)
        return d / f"step_{seq}.sqlite3"

    # ------------------------------------------------------------------
    # 查询辅助
    # ------------------------------------------------------------------
    def list_branches(self) -> list[sqlite3.Row]:
        conn = self._meta_conn()
        try:
            return conn.execute(
                "SELECT b.*, "
                "(SELECT COUNT(*) FROM steps s WHERE s.branch_id=b.id "
                "AND s.action != 'INIT') AS step_count, "
                "(SELECT MAX(seq) FROM steps s WHERE s.branch_id=b.id) AS max_seq "
                "FROM branches b ORDER BY b.created_at").fetchall()
        finally:
            conn.close()

    def get_branch(self, branch_id: str) -> sqlite3.Row:
        conn = self._meta_conn()
        try:
            row = conn.execute(
                "SELECT * FROM branches WHERE id=?", (branch_id,)).fetchone()
            if not row:
                raise SQLError("分支不存在。")
            return row
        finally:
            conn.close()

    def list_steps(self, branch_id: str) -> list[sqlite3.Row]:
        conn = self._meta_conn()
        try:
            return conn.execute(
                "SELECT * FROM steps WHERE branch_id=? ORDER BY seq",
                (branch_id,)).fetchall()
        finally:
            conn.close()

    def get_step(self, branch_id: str, seq: int) -> sqlite3.Row:
        conn = self._meta_conn()
        try:
            row = conn.execute(
                "SELECT * FROM steps WHERE branch_id=? AND seq=?",
                (branch_id, seq)).fetchone()
            if not row:
                raise SQLError("该节点不存在。")
            return row
        finally:
            conn.close()

    @staticmethod
    def step_query(row: sqlite3.Row) -> dict | None:
        if row["query_json"]:
            return json.loads(row["query_json"])
        return None

    # ------------------------------------------------------------------
    # 执行一条语句（成功才落步骤；失败回滚，分支停在上一成功步）
    # ------------------------------------------------------------------
    def execute_step(self, branch_id: str, sql: str) -> dict:
        with self.lock:
            branch = self.get_branch(branch_id)
            working = self._branch_db(branch_id)
            if not working.exists():
                raise SQLError("分支工作库缺失，请联系管理员。")
            conn = connect(working, authorizer=True)
            try:
                outcome = execute_statement(conn, sql)
            finally:
                conn.close()

            meta = self._meta_conn()
            try:
                last_seq = meta.execute(
                    "SELECT MAX(seq) AS m FROM steps WHERE branch_id=?",
                    (branch_id,)).fetchone()["m"]
                seq = (last_seq or 0) + 1
                snap = self._snapshot_path(branch_id, seq)
                size = copy_db(working, snap)
                now = time.time()
                step_id = _new_id("st")
                query_json = (json.dumps(outcome.query.to_jsonable(),
                                         ensure_ascii=False)
                              if outcome.query else None)
                meta.execute(
                    "INSERT INTO steps (id, branch_id, seq, action, sql, "
                    "changes, query_json, snapshot_path, snapshot_bytes, "
                    "origin, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    "'live', ?)",
                    (step_id, branch_id, seq, outcome.action, sql.strip(),
                     outcome.changes, query_json, str(snap), size, now))
                meta.execute(
                    "INSERT INTO events (id, kind, branch_id, step_id, "
                    "statements_rerun, detail, created_at) VALUES "
                    "(?, 'EXECUTE', ?, ?, 0, ?, ?)",
                    (_new_id("ev"), branch_id, step_id,
                     f"{outcome.action} 成功", now))
                return {
                    "seq": seq,
                    "action": outcome.action,
                    "changes": outcome.changes,
                    "query": outcome.query.to_jsonable() if outcome.query else None,
                    "snapshot_bytes": size,
                }
            finally:
                meta.close()

    # ------------------------------------------------------------------
    # 回看节点：直接打开历史快照，不重跑任何语句
    # ------------------------------------------------------------------
    def review(self, branch_id: str, seq: int) -> dict:
        with self.lock:
            self.get_branch(branch_id)
            step = self.get_step(branch_id, seq)
            snap = Path(step["snapshot_path"])
            conn = connect(snap)
            try:
                tables = dump_tables(conn)
            finally:
                conn.close()
            meta = self._meta_conn()
            try:
                now = time.time()
                meta.execute(
                    "INSERT INTO events (id, kind, branch_id, step_id, "
                    "statements_rerun, detail, created_at) VALUES "
                    "(?, 'REVIEW', ?, ?, 0, ?, ?)",
                    (_new_id("ev"), branch_id, step["id"],
                     f"回看节点 #{seq}（直接读快照，重跑 0 条）", now))
            finally:
                meta.close()
            return {
                "step": dict(step),
                "query": self.step_query(step),
                "tables": {k: v.to_jsonable() for k, v in tables.items()},
                "rerun": 0,
            }

    # ------------------------------------------------------------------
    # 当前工作库状态
    # ------------------------------------------------------------------
    def current_state(self, branch_id: str) -> dict:
        with self.lock:
            self.get_branch(branch_id)
            working = self._branch_db(branch_id)
            conn = connect(working)
            try:
                tables = dump_tables(conn)
            finally:
                conn.close()
            return {k: v.to_jsonable() for k, v in tables.items()}

    # ------------------------------------------------------------------
    # 从某节点分叉：在新分支上从种子库重放 1..seq，逐句留快照
    # ------------------------------------------------------------------
    def fork(self, branch_id: str, seq: int, name: str) -> dict:
        with self.lock:
            parent = self.get_branch(branch_id)
            if seq < 0:
                raise SQLError("节点序号非法。")
            parent_steps = self.list_steps(branch_id)
            live_steps = [s for s in parent_steps if s["action"] != "INIT"]
            if seq > len(live_steps):
                raise SQLError("分叉节点超出分支长度。")
            if not name or not name.strip():
                raise SQLError("分支名称不能为空。")

            new_id = _new_id("br")
            new_working = self._branch_db(new_id)
            # 从种子库开始
            copy_db(self.seed_path, new_working)
            # 初始快照
            snap0 = self._snapshot_path(new_id, 0)
            size0 = copy_db(self.seed_path, snap0)

            to_replay = live_steps[:seq]
            conn = connect(new_working)  # 重放已校验过的历史语句，不再挂授权器
            try:
                for i, ps in enumerate(to_replay, start=1):
                    execute_statement(conn, ps["sql"])
                    snap = self._snapshot_path(new_id, i)
                    copy_db(new_working, snap)
            finally:
                conn.close()

            # 确定性校验：新分支末端与父分支同序号快照的表数据必须完全一致
            parent_tip = self.get_step(branch_id, seq)
            same = self._logically_equal(new_working,
                                         Path(parent_tip["snapshot_path"]))

            meta = self._meta_conn()
            try:
                now = time.time()
                meta.execute(
                    "INSERT INTO branches (id, name, parent_branch_id, "
                    "fork_from_seq, source_rerun_count, replay_verified, "
                    "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (new_id, name.strip(), branch_id, seq, seq,
                     1 if same else 0, now))
                meta.execute(
                    "INSERT INTO steps (id, branch_id, seq, action, sql, "
                    "snapshot_path, snapshot_bytes, origin, created_at) "
                    "VALUES (?, ?, 0, 'INIT', '', ?, ?, 'seed', ?)",
                    (_new_id("st"), new_id, str(snap0), size0, now))
                for i, ps in enumerate(to_replay, start=1):
                    snap = self._snapshot_path(new_id, i)
                    meta.execute(
                        "INSERT INTO steps (id, branch_id, seq, action, sql, "
                        "changes, query_json, snapshot_path, snapshot_bytes, "
                        "origin, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, "
                        "?, 'replay', ?)",
                        (_new_id("st"), new_id, i, ps["action"], ps["sql"],
                         ps["changes"], ps["query_json"], str(snap),
                         snap.stat().st_size, now))
                meta.execute(
                    "INSERT INTO events (id, kind, branch_id, step_id, "
                    "statements_rerun, detail, created_at) VALUES "
                    "(?, 'FORK', ?, NULL, ?, ?, ?)",
                    (_new_id("ev"), new_id, seq,
                     f"从分支「{parent['name']}」#{seq} 分叉，重放 {seq} 条"
                     f"，确定性校验={'通过' if same else '失败'}", now))
            finally:
                meta.close()
            return {
                "branch_id": new_id,
                "name": name.strip(),
                "rerun": seq,
                "verified": same,
            }

    @staticmethod
    def _logically_equal(path_a: Path, path_b: Path) -> bool:
        ca = connect(path_a)
        cb = connect(path_b)
        try:
            da = dump_tables(ca)
            db = dump_tables(cb)
            for t in TABLES:
                if da[t].columns != db[t].columns:
                    return False
                if da[t].rows != db[t].rows:
                    return False
            return True
        finally:
            ca.close()
            cb.close()

    # ------------------------------------------------------------------
    # 讲义：冻结两个不同分支的 SELECT 步骤
    # ------------------------------------------------------------------
    def create_handout(self, title: str, items: list[dict]) -> dict:
        with self.lock:
            if not isinstance(items, list):
                raise SQLError("讲义条目格式非法。")
            if len(items) != 2:
                raise SQLError("讲义必须且只能选择两个查询步骤。")
            if not title or not title.strip():
                raise SQLError("讲义标题不能为空。")
            frozen = []
            branch_ids = set()
            for pos, spec in enumerate(items, start=1):
                if not isinstance(spec, dict) or "branch_id" not in spec or "seq" not in spec:
                    raise SQLError(f"第 {pos} 个讲义条目格式非法。")
                try:
                    seq = int(spec["seq"])
                except (TypeError, ValueError):
                    raise SQLError(f"第 {pos} 个讲义条目的节点序号非法。")
                step = self.get_step(spec["branch_id"], seq)
                if step["action"] != "SELECT":
                    raise SQLError(f"第 {pos} 项不是 SELECT 查询，无法制讲义。")
                branch = self.get_step_branch(spec["branch_id"])
                branch_ids.add(spec["branch_id"])
                frozen.append({
                    "position": pos,
                    "branch_id": spec["branch_id"],
                    "branch_name": branch["name"],
                    "step_seq": step["seq"],
                    "sql": step["sql"],
                    "query_json": step["query_json"],
                })
            if len(branch_ids) != 2:
                raise SQLError("两个查询步骤必须来自不同分支。")
            meta = self._meta_conn()
            try:
                now = time.time()
                hid = _new_id("hd")
                meta.execute(
                    "INSERT INTO handouts (id, title, created_at) VALUES "
                    "(?, ?, ?)", (hid, title.strip(), now))
                for f in frozen:
                    meta.execute(
                        "INSERT INTO handout_items (id, handout_id, position, "
                        "branch_id, branch_name, step_seq, sql, query_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (_new_id("hi"), hid, f["position"], f["branch_id"],
                         f["branch_name"], f["step_seq"], f["sql"],
                         f["query_json"]))
                meta.execute(
                    "INSERT INTO events (id, kind, branch_id, step_id, "
                    "statements_rerun, detail, created_at) VALUES "
                    "(?, 'HANDOUT', NULL, NULL, 0, ?, ?)",
                    (_new_id("ev"), f"生成讲义《{title.strip()}》", now))
            finally:
                meta.close()
            return {"handout_id": hid}

    def get_step_branch(self, branch_id: str) -> sqlite3.Row:
        return self.get_branch(branch_id)

    def list_handouts(self) -> list[sqlite3.Row]:
        conn = self._meta_conn()
        try:
            return conn.execute(
                "SELECT * FROM handouts ORDER BY created_at DESC").fetchall()
        finally:
            conn.close()

    def get_handout(self, handout_id: str) -> dict:
        conn = self._meta_conn()
        try:
            h = conn.execute("SELECT * FROM handouts WHERE id=?",
                             (handout_id,)).fetchone()
            if not h:
                raise SQLError("讲义不存在。")
            items = conn.execute(
                "SELECT * FROM handout_items WHERE handout_id=? "
                "ORDER BY position", (handout_id,)).fetchall()
            out_items = []
            for it in items:
                d = dict(it)
                d["query"] = json.loads(d.pop("query_json"))
                out_items.append(d)
            return {"handout": dict(h), "handout_items": out_items}
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 统计：重跑语句数、历史副本字节数、事件流
    # ------------------------------------------------------------------
    def stats(self) -> dict:
        conn = self._meta_conn()
        try:
            total_rerun = conn.execute(
                "SELECT COALESCE(SUM(statements_rerun),0) AS n FROM events"
            ).fetchone()["n"]
            rerun_by_kind = conn.execute(
                "SELECT kind, SUM(statements_rerun) AS n FROM events "
                "GROUP BY kind").fetchall()
            events = conn.execute(
                "SELECT * FROM events ORDER BY created_at DESC LIMIT 30"
            ).fetchall()
            n_branches = conn.execute(
                "SELECT COUNT(*) AS n FROM branches").fetchone()["n"]
            n_steps = conn.execute(
                "SELECT COUNT(*) AS n FROM steps WHERE action != 'INIT'"
            ).fetchone()["n"]
            n_handouts = conn.execute(
                "SELECT COUNT(*) AS n FROM handouts").fetchone()["n"]
        finally:
            conn.close()

        snapshot_bytes = 0
        snapshot_files = 0
        for p in self.snapshots_dir.rglob("*.sqlite3"):
            snapshot_bytes += p.stat().st_size
            snapshot_files += 1
        seed_bytes = self.seed_path.stat().st_size if self.seed_path.exists() else 0
        working_bytes = 0
        for p in self.branches_dir.glob("*.sqlite3"):
            working_bytes += p.stat().st_size
        return {
            "total_rerun": total_rerun,
            "rerun_by_kind": {r["kind"]: r["n"] for r in rerun_by_kind},
            "events": [dict(e) for e in events],
            "n_branches": n_branches,
            "n_steps": n_steps,
            "n_handouts": n_handouts,
            "snapshot_bytes": snapshot_bytes,
            "snapshot_files": snapshot_files,
            "seed_bytes": seed_bytes,
            "retained_bytes": snapshot_bytes + seed_bytes,
            "working_bytes": working_bytes,
        }

    # ==================================================================
    # 事务演练（A 写连接 / B 读连接，共享一个练习库）
    # ==================================================================
    def _practice_db(self, drill_id: str) -> Path:
        return self.practice_dir / f"{drill_id}.sqlite3"

    def shutdown(self) -> None:
        """关闭全部演练长连接（进程退出或测试模拟重启前调用）。

        未提交的写事务由 SQLite 在连接关闭时自动回滚，已提交内容保留。
        """
        with self.lock:
            for session in list(self.sessions.values()):
                session.close()
            self.sessions.clear()

    def _recover_drills(self) -> None:
        """进程启动时：把仍处于 active 的演练标记为中断（连接不预开，按需恢复）。"""
        with self.lock:
            conn = self._meta_conn()
            try:
                rows = conn.execute(
                    "SELECT id FROM drills WHERE status='active'").fetchall()
                now = time.time()
                for r in rows:
                    conn.execute(
                        "UPDATE drills SET interrupted=1 WHERE id=?", (r["id"],))
                    conn.execute(
                        "INSERT INTO events (id, kind, branch_id, step_id, "
                        "statements_rerun, detail, created_at) VALUES "
                        "(?, 'DRILL', NULL, NULL, 0, ?, ?)",
                        (_new_id("ev"), f"演练 {r['id']} 随进程重启被标记为中断", now))
                    conn.execute(
                        "INSERT INTO drill_actions (id, drill_id, seq, role, "
                        "kind, detail, created_at) VALUES "
                        "(?, ?, (SELECT COALESCE(MAX(seq),0)+1 FROM drill_actions d "
                        "WHERE d.drill_id=?), 'SYS', 'INTERRUPTED', ?, ?)",
                        (_new_id("da"), r["id"], r["id"],
                         "进程重启：连接已关闭，未提交事务被 SQLite 自动回滚", now))
            finally:
                conn.close()

    def _log_action(self, meta: sqlite3.Connection, drill_id: str, role: str,
                    kind: str, *, sql: str = "", ok: bool = True,
                    changes: int = 0, query: dict | None = None,
                    detail: str = "") -> None:
        now = time.time()
        meta.execute(
            "INSERT INTO drill_actions (id, drill_id, seq, role, kind, sql, "
            "ok, changes, query_json, detail, created_at) VALUES "
            "(?, ?, (SELECT COALESCE(MAX(seq),0)+1 FROM drill_actions d "
            "WHERE d.drill_id=?), ?, ?, ?, ?, ?, ?, ?, ?)",
            (_new_id("da"), drill_id, drill_id, role, kind, sql,
             1 if ok else 0, changes,
             json.dumps(query, ensure_ascii=False) if query else None,
             detail, now))

    def _get_drill_row(self, drill_id: str) -> sqlite3.Row:
        conn = self._meta_conn()
        try:
            row = conn.execute(
                "SELECT * FROM drills WHERE id=?", (drill_id,)).fetchone()
            if not row:
                raise SQLError("演练不存在。")
            return row
        finally:
            conn.close()

    def list_drills(self) -> list[dict]:
        conn = self._meta_conn()
        try:
            rows = conn.execute(
                "SELECT d.*, b.name AS origin_branch_name FROM drills d "
                "JOIN branches b ON b.id=d.origin_branch_id "
                "ORDER BY d.created_at DESC").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["live"] = int(d["status"] == "active" and d["id"] in self.sessions)
                out.append(d)
            return out
        finally:
            conn.close()

    def list_drill_actions(self, drill_id: str) -> list[dict]:
        conn = self._meta_conn()
        try:
            rows = conn.execute(
                "SELECT * FROM drill_actions WHERE drill_id=? ORDER BY seq",
                (drill_id,)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["query"] = json.loads(d["query_json"]) if d["query_json"] else None
                d.pop("query_json", None)
                out.append(d)
            return out
        finally:
            conn.close()

    def create_drill(self, branch_id: str, seq: int, name: str) -> dict:
        """从分支某节点的快照开一场新演练（练习库与原分支完全独立）。"""
        with self.lock:
            branch = self.get_branch(branch_id)
            if seq < 0:
                raise SQLError("节点序号非法。")
            if not isinstance(name, str):
                raise SQLError("演练名称必须是字符串。")
            live = [s for s in self.list_steps(branch_id) if s["action"] != "INIT"]
            if seq > len(live):
                raise SQLError("起点节点超出分支长度。")
            step = self.get_step(branch_id, seq)
            title = name.strip() or f"演练：{branch['name']} 节点 #{seq}"

            drill_id = _new_id("dr")
            practice = self._practice_db(drill_id)
            # 起点取自该节点快照：复制为独立练习库，原分支库不受任何影响
            copy_db(Path(step["snapshot_path"]), practice)

            meta = self._meta_conn()
            try:
                now = time.time()
                meta.execute(
                    "INSERT INTO drills (id, name, origin_branch_id, origin_seq, "
                    "db_path, status, interrupted, created_at) VALUES "
                    "(?, ?, ?, ?, ?, 'active', 0, ?)",
                    (drill_id, title, branch_id, seq, str(practice), now))
                self._log_action(
                    meta, drill_id, "SYS", "CREATE",
                    detail=f"从分支「{branch['name']}」节点 #{seq} 快照创建练习库")
                meta.execute(
                    "INSERT INTO events (id, kind, branch_id, step_id, "
                    "statements_rerun, detail, created_at) VALUES "
                    "(?, 'DRILL', ?, NULL, 0, ?, ?)",
                    (_new_id("ev"), branch_id,
                     f"开始事务演练「{title}」（起点 #{seq}）", now))
            finally:
                meta.close()

            session = DrillSession(practice)
            self.sessions[drill_id] = session
            return {"drill_id": drill_id, "name": title}

    def _active_session(self, drill_id: str) -> tuple[sqlite3.Row, DrillSession]:
        with self.lock:
            row = self._get_drill_row(drill_id)
            if row["status"] != "active":
                raise SQLError("演练已结束，请在列表页回看其操作记录。")
            session = self.sessions.get(drill_id)
            if session is None:
                raise SQLError("演练处于中断状态，请先「恢复进度」或「从原节点重开」。")
            return row, session

    def resume_drill(self, drill_id: str) -> dict:
        """恢复中断演练：重新打开练习库连接（已提交内容保留，未提交已回滚）。"""
        with self.lock:
            row = self._get_drill_row(drill_id)
            if row["status"] != "active":
                raise SQLError("演练已结束，无需恢复。")
            if drill_id in self.sessions:
                return {"drill_id": drill_id, "restarted": False}
            practice = Path(row["db_path"])
            if not practice.exists():
                raise SQLError("练习库文件已不存在，无法恢复，请改为从原节点重开。")
            session = DrillSession(practice)
            self.sessions[drill_id] = session
            meta = self._meta_conn()
            try:
                meta.execute(
                    "UPDATE drills SET interrupted=0 WHERE id=?", (drill_id,))
                self._log_action(
                    meta, drill_id, "SYS", "RESUME",
                    detail="恢复演练：重新打开 A/B 连接；已提交内容保留，"
                           "未提交事务此前已被 SQLite 自动回滚")
            finally:
                meta.close()
            return {"drill_id": drill_id, "restarted": False}

    def restart_drill(self, drill_id: str) -> dict:
        """从原节点重开：丢弃练习库现状，重新复制起点快照，连接全部换新。"""
        with self.lock:
            row = self._get_drill_row(drill_id)
            if row["status"] != "active":
                raise SQLError("演练已结束，不能重开。")
            old = self.sessions.pop(drill_id, None)
            if old is not None:
                old.close()
            practice = Path(row["db_path"])
            if practice.exists():
                practice.unlink()
            for sidecar in (Path(str(practice) + "-wal"),
                            Path(str(practice) + "-shm")):
                if sidecar.exists():
                    sidecar.unlink()
            step = self.get_step(row["origin_branch_id"], row["origin_seq"])
            copy_db(Path(step["snapshot_path"]), practice)
            session = DrillSession(practice)
            self.sessions[drill_id] = session

            meta = self._meta_conn()
            try:
                meta.execute(
                    "UPDATE drills SET interrupted=0 WHERE id=?", (drill_id,))
                self._log_action(
                    meta, drill_id, "SYS", "RESTART",
                    detail=f"从原节点 #{row['origin_seq']} 快照重开，"
                           "练习库已恢复到起点，之前的演练改动作废")
            finally:
                meta.close()
            return {"drill_id": drill_id, "restarted": True}

    def finish_drill(self, drill_id: str) -> None:
        """结束演练：关闭连接并删除练习库（元数据与操作记录保留）。"""
        with self.lock:
            row = self._get_drill_row(drill_id)
            if row["status"] != "active":
                raise SQLError("演练已经结束。")
            session = self.sessions.pop(drill_id, None)
            if session is not None:
                session.close()  # 未提交事务随连接关闭自动回滚
            practice = Path(row["db_path"])
            for p in (practice,
                      Path(str(practice) + "-wal"),
                      Path(str(practice) + "-shm")):
                if p.exists():
                    p.unlink()
            meta = self._meta_conn()
            try:
                now = time.time()
                meta.execute(
                    "UPDATE drills SET status='finished', interrupted=0, "
                    "finished_at=? WHERE id=?", (now, drill_id))
                self._log_action(
                    meta, drill_id, "SYS", "FINISH",
                    detail="结束演练：练习库已释放（删除），分支数据自始至终不受影响")
                meta.execute(
                    "INSERT INTO events (id, kind, branch_id, step_id, "
                    "statements_rerun, detail, created_at) VALUES "
                    "(?, 'DRILL', NULL, NULL, 0, ?, ?)",
                    (_new_id("ev"), f"结束演练「{row['name']}」，练习库已释放", now))
            finally:
                meta.close()

    # ------------------------------------------------------------------
    # A / B 操作（每个动作落一条 drill_actions，失败也记录）
    # ------------------------------------------------------------------
    def _record(self, drill_id: str, role: str, kind: str, **kw) -> None:
        meta = self._meta_conn()
        try:
            self._log_action(meta, drill_id, role, kind, **kw)
        finally:
            meta.close()

    def drill_a_begin(self, drill_id: str) -> None:
        _, session = self._active_session(drill_id)
        try:
            session.a_begin()
        except SQLError as exc:
            self._record(drill_id, "A", "BEGIN", ok=False, detail=str(exc))
            raise
        self._record(drill_id, "A", "BEGIN", detail="A 开启写事务 BEGIN IMMEDIATE")

    def drill_a_execute(self, drill_id: str, sql: str) -> dict:
        _, session = self._active_session(drill_id)
        try:
            changes = session.a_execute(sql)
        except SQLError as exc:
            self._record(drill_id, "A", "EXECUTE", sql=sql.strip(), ok=False,
                         detail=str(exc))
            raise
        self._record(drill_id, "A", "EXECUTE", sql=sql.strip(), changes=changes,
                     detail=f"写事务内执行成功，影响 {changes} 行（尚未提交）")
        return {"changes": changes}

    def drill_a_commit(self, drill_id: str) -> None:
        _, session = self._active_session(drill_id)
        try:
            session.a_commit()
        except SQLError as exc:
            self._record(drill_id, "A", "COMMIT", ok=False, detail=str(exc))
            raise
        self._record(drill_id, "A", "COMMIT", detail="A 提交写事务，改动对其他连接可见")

    def drill_a_rollback(self, drill_id: str) -> None:
        _, session = self._active_session(drill_id)
        try:
            session.a_rollback()
        except SQLError as exc:
            self._record(drill_id, "A", "ROLLBACK", ok=False, detail=str(exc))
            raise
        self._record(drill_id, "A", "ROLLBACK", detail="A 回滚写事务，本事务全部改动撤销")

    def drill_b_begin_read(self, drill_id: str) -> None:
        _, session = self._active_session(drill_id)
        try:
            session.b_begin_read()
        except SQLError as exc:
            self._record(drill_id, "B", "BEGIN_READ", ok=False, detail=str(exc))
            raise
        self._record(drill_id, "B", "BEGIN_READ",
                     detail="B 开启读事务，首次查询时取得一致性快照")

    def drill_b_end_read(self, drill_id: str) -> None:
        _, session = self._active_session(drill_id)
        try:
            session.b_end_read()
        except SQLError as exc:
            self._record(drill_id, "B", "END_READ", ok=False, detail=str(exc))
            raise
        self._record(drill_id, "B", "END_READ",
                     detail="B 结束读事务，快照释放；再查将读到最新已提交数据")

    def drill_b_query(self, drill_id: str, sql: str) -> dict:
        _, session = self._active_session(drill_id)
        in_tx = session.state().b_in_tx
        try:
            result = session.b_query(sql)
        except SQLError as exc:
            self._record(drill_id, "B", "QUERY", sql=sql.strip(), ok=False,
                         detail=str(exc))
            raise
        payload = result.to_jsonable()
        self._record(
            drill_id, "B", "QUERY", sql=sql.strip(), query=payload,
            detail=("读事务内查询（沿用同一快照，看不到别人的新提交）" if in_tx
                    else "自动提交查询（读到最新已提交数据）"))
        return payload

    def drill_b_roster(self, drill_id: str) -> dict:
        _, session = self._active_session(drill_id)
        in_tx = session.state().b_in_tx
        result = session.b_roster()
        payload = result.to_jsonable()
        self._record(
            drill_id, "B", "ROSTER", sql=ROSTER_SQL, query=payload,
            detail=("读事务内查看选课名单（快照视图）" if in_tx
                    else "查看选课名单（最新已提交视图）"))
        return payload

    # ------------------------------------------------------------------
    # 演练工作台聚合数据
    # ------------------------------------------------------------------
    def drill_detail(self, drill_id: str) -> dict:
        with self.lock:
            row = self._get_drill_row(drill_id)
            branch = self.get_branch(row["origin_branch_id"])
            data = {
                "drill": dict(row),
                "origin_branch_name": branch["name"],
                "actions": self.list_drill_actions(drill_id),
                "session": None,
                "tables": None,
            }
            session = self.sessions.get(drill_id)
            if row["status"] == "active":
                if session is not None:
                    st = session.state()
                    data["session"] = {
                        "a_in_tx": st.a_in_tx,
                        "b_in_tx": st.b_in_tx,
                    }
                    data["tables"] = {
                        k: v.to_jsonable()
                        for k, v in session.latest_tables().items()}
                else:
                    # 中断态：直接只读打开练习库展示落盘的最后状态
                    practice = Path(row["db_path"])
                    if practice.exists():
                        conn = connect(practice)
                        try:
                            data["tables"] = {
                                k: v.to_jsonable()
                                for k, v in dump_tables(conn).items()}
                        finally:
                            conn.close()
                    else:
                        # 练习库文件缺失（如被外部清理）：提示走“从原节点重开”
                        data["missing_db"] = True
            return data
