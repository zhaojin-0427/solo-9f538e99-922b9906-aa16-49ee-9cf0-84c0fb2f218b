"""事务演练端到端测试：交错读写、快照隔离、回滚、重启恢复与练习库隔离。"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_app  # noqa: E402
from app.database import connect  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    global _LAST_APP
    monkeypatch.setenv("DEMO_DATA_DIR", str(tmp_path / "data"))
    app = create_app()
    app.config["TESTING"] = True
    _LAST_APP = app
    return app.test_client()


_LAST_APP = None


def _fresh_app(tmp_path):
    """模拟“用原卷重启”：先关闭旧进程的演练连接，再让新 Store 指向同一数据目录。"""
    global _LAST_APP
    if _LAST_APP is not None:
        _LAST_APP.config["STORE"].shutdown()
    import os
    os.environ["DEMO_DATA_DIR"] = str(tmp_path / "data")
    app = create_app()
    app.config["TESTING"] = True
    _LAST_APP = app
    return app


def get_json(resp):
    assert resp.status_code == 200, resp.data
    data = resp.get_json()
    assert data["ok"], data
    return data["result"]


def fail_json(resp):
    assert resp.status_code == 400, resp.data
    data = resp.get_json()
    assert not data["ok"]
    return data["error"]


def main_branch_id(client):
    import re
    html = client.get("/").get_data(as_text=True)
    m = re.search(r"/\?branch=(br_[0-9a-f]+)", html)
    assert m, html
    return m.group(1)


def roster(resp_result):
    """从 B 的名单查询结果取 (sno, cno) 有序对。"""
    return [(r[0], r[1]) for r in resp_result["rows"]]


def create_drill(client, bid, seq=0, name=""):
    return get_json(client.post(
        f"/api/branches/{bid}/drills/{seq}", json={"name": name}))


def b_roster(client, did):
    return get_json(client.post(f"/api/drills/{did}/b/roster"))


def a_exec(client, did, sql):
    return get_json(client.post(
        f"/api/drills/{did}/a/execute", json={"sql": sql}))


# ----------------------------------------------------------------------
def test_drill_created_from_node_uses_independent_practice_db(client):
    bid = main_branch_id(client)
    # 原分支先执行一步写操作，再从节点 0（初始快照）开演练
    get_json(client.post(
        f"/api/branches/{bid}/execute",
        json={"sql": "INSERT INTO enrollment (sno, cno) VALUES ('S003', 'C01')"}))
    drill = create_drill(client, bid, seq=0, name="隔离演练")
    did = drill["drill_id"]

    # 练习库文件确实存在于 practice 目录
    store = client.application.config["STORE"]
    db_path = Path(store._practice_db(did))
    assert db_path.exists()

    # 起点为节点 0：9 条初始选课；原分支的新步骤不在练习库里
    detail = get_json(client.get(f"/api/drills/{did}"))
    assert detail["session"] == {"a_in_tx": False, "b_in_tx": False}
    practice_rows = detail["tables"]["enrollment"]["rows"]
    assert len(practice_rows) == 9
    assert ["S003", "C01", None] not in practice_rows

    # 演练列表/工作台页面可打开
    assert did in client.get("/drills").get_data(as_text=True)
    assert "隔离演练" in client.get(f"/drills/{did}").get_data(as_text=True)


def test_uncommitted_write_invisible_to_b(client):
    bid = main_branch_id(client)
    did = create_drill(client, bid)["drill_id"]

    before = roster(b_roster(client, did))
    assert ("S003", "C01") not in before

    # A 开事务并写入，但不提交
    get_json(client.post(f"/api/drills/{did}/a/begin"))
    r = a_exec(client, did, "INSERT INTO enrollment (sno, cno) VALUES ('S003', 'C01')")
    assert r["changes"] == 1

    # B 直接 SELECT：仍是提交前的名单
    seen = roster(b_roster(client, did))
    assert seen == before
    assert ("S003", "C01") not in seen

    # 自定义 SELECT 同样看不到未提交的新选课
    q = get_json(client.post(
        f"/api/drills/{did}/b/query",
        json={"sql": "SELECT sno, cno FROM enrollment WHERE sno='S003' AND cno='C01'"}))
    assert q["rows"] == []


def test_read_transaction_keeps_snapshot_after_commit_then_refresh(client):
    bid = main_branch_id(client)
    did = create_drill(client, bid)["drill_id"]

    # B 先开读事务并查第一次（取得快照）
    get_json(client.post(f"/api/drills/{did}/b/begin-read"))
    snap_before = roster(b_roster(client, did))

    # A 写并提交
    get_json(client.post(f"/api/drills/{did}/a/begin"))
    a_exec(client, did, "INSERT INTO enrollment (sno, cno) VALUES ('S003', 'C01')")
    get_json(client.post(f"/api/drills/{did}/a/commit"))

    # B 仍在原读事务里：继续看到第一次查询时的名单
    stuck = roster(b_roster(client, did))
    assert stuck == snap_before
    assert ("S003", "C01") not in stuck

    # B 结束读事务后重查：看到新名单
    get_json(client.post(f"/api/drills/{did}/b/end-read"))
    after = roster(b_roster(client, did))
    assert ("S003", "C01") in after
    assert len(after) == len(snap_before) + 1


def test_rollback_then_fresh_read_sees_last_committed_roster(client):
    bid = main_branch_id(client)
    did = create_drill(client, bid)["drill_id"]

    # 先制造一次已提交的改动（最后提交的名单 = 10 条）
    get_json(client.post(f"/api/drills/{did}/a/begin"))
    a_exec(client, did, "INSERT INTO enrollment (sno, cno) VALUES ('S003', 'C01')")
    get_json(client.post(f"/api/drills/{did}/a/commit"))

    # 第二个事务再写一条，然后回滚
    get_json(client.post(f"/api/drills/{did}/a/begin"))
    a_exec(client, did, "INSERT INTO enrollment (sno, cno) VALUES ('S004', 'C03')")
    get_json(client.post(f"/api/drills/{did}/a/rollback"))

    # B 开一个新读事务查看：回滚的那条不存在，只看到最后提交的名单
    get_json(client.post(f"/api/drills/{did}/b/begin-read"))
    rows = roster(b_roster(client, did))
    assert ("S003", "C01") in rows
    assert ("S004", "C03") not in rows
    assert len(rows) == 10
    get_json(client.post(f"/api/drills/{did}/b/end-read"))

    # 回滚后 A 已不在事务中，再开/回滚应报错并被记录为失败动作
    err = fail_json(client.post(f"/api/drills/{did}/a/rollback"))
    assert "事务" in err


def test_statement_error_keeps_transaction_open_and_rolls_back_statement(client):
    bid = main_branch_id(client)
    did = create_drill(client, bid)["drill_id"]
    get_json(client.post(f"/api/drills/{did}/a/begin"))
    # 外键违规：学生不存在
    err = fail_json(client.post(
        f"/api/drills/{did}/a/execute",
        json={"sql": "INSERT INTO enrollment (sno, cno) VALUES ('S999', 'C01')"}))
    assert "FOREIGN KEY" in err.upper() or "外键" in err
    # 事务仍开启：随后合法语句可以继续，最后整体提交
    a_exec(client, did, "INSERT INTO enrollment (sno, cno) VALUES ('S005', 'C01')")
    get_json(client.post(f"/api/drills/{did}/a/commit"))
    rows = roster(b_roster(client, did))
    assert ("S005", "C01") in rows
    assert ("S999", "C01") not in rows


def test_role_guardrails(client):
    bid = main_branch_id(client)
    did = create_drill(client, bid)["drill_id"]
    # A 未开事务不能写
    fail_json(client.post(
        f"/api/drills/{did}/a/execute",
        json={"sql": "INSERT INTO enrollment (sno, cno) VALUES ('S003','C01')"}))
    # A 不接受 SELECT
    get_json(client.post(f"/api/drills/{did}/a/begin"))
    fail_json(client.post(
        f"/api/drills/{did}/a/execute", json={"sql": "SELECT * FROM enrollment"}))
    # B 不接受写语句
    fail_json(client.post(
        f"/api/drills/{did}/b/query",
        json={"sql": "DELETE FROM enrollment WHERE sno='S001'"}))
    # B 的安全边界仍然生效（禁止 sqlite_master）
    fail_json(client.post(
        f"/api/drills/{did}/b/query",
        json={"sql": "SELECT * FROM sqlite_master"}))
    get_json(client.post(f"/api/drills/{did}/a/rollback"))


def test_practice_changes_never_touch_origin_branch(client):
    bid = main_branch_id(client)
    did = create_drill(client, bid)["drill_id"]
    # 演练里做提交、回滚、再提交
    get_json(client.post(f"/api/drills/{did}/a/begin"))
    a_exec(client, did, "INSERT INTO enrollment (sno, cno) VALUES ('S003', 'C01')")
    a_exec(client, did, "DELETE FROM enrollment WHERE sno='S001' AND cno='C02'")
    get_json(client.post(f"/api/drills/{did}/a/commit"))

    # 原分支当前工作库仍是 9 条初始数据
    store = client.application.config["STORE"]
    current = store.current_state(bid)
    assert current["enrollment"]["row_count"] == 9
    assert ["S003", "C01", None] not in current["enrollment"]["rows"]
    assert ["S001", "C02", 76] in current["enrollment"]["rows"]

    # 原分支可以正常续写新步骤，与演练互不影响
    get_json(client.post(
        f"/api/branches/{bid}/execute",
        json={"sql": "UPDATE enrollment SET score=100 WHERE sno='S001' AND cno='C01'"}))
    detail = get_json(client.get(f"/api/drills/{did}"))
    # 练习库里 S001/C01 的分数没有被原分支改动影响
    practice = detail["tables"]["enrollment"]["rows"]
    s001c01 = [r for r in practice if r[0] == "S001" and r[1] == "C01"][0]
    assert s001c01[2] == 88


def test_finish_releases_practice_db_but_keeps_records(client):
    bid = main_branch_id(client)
    did = create_drill(client, bid)["drill_id"]
    get_json(client.post(f"/api/drills/{did}/a/begin"))
    a_exec(client, did, "INSERT INTO enrollment (sno, cno) VALUES ('S003', 'C01')")
    get_json(client.post(f"/api/drills/{did}/a/commit"))

    store = client.application.config["STORE"]
    db_path = store._practice_db(did)
    assert db_path.exists()
    get_json(client.post(f"/api/drills/{did}/finish"))
    # 练习库及 wal/shm 全部释放
    assert not db_path.exists()
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()
    assert did not in store.sessions

    # 元数据与操作记录保留：工作台仍可回看
    detail = get_json(client.get(f"/api/drills/{did}"))
    assert detail["drill"]["status"] == "finished"
    kinds = [a["kind"] for a in detail["actions"]]
    assert "CREATE" in kinds and "COMMIT" in kinds and "FINISH" in kinds

    # 结束后不能再操作连接
    fail_json(client.post(f"/api/drills/{did}/a/begin"))
    # 重复结束报错
    fail_json(client.post(f"/api/drills/{did}/finish"))


def test_restart_with_uncommitted_tx_marks_interrupted_and_resumes(client, tmp_path):
    bid = main_branch_id(client)
    did = create_drill(client, bid)["drill_id"]
    # 已提交一条 + 未提交一条
    get_json(client.post(f"/api/drills/{did}/a/begin"))
    a_exec(client, did, "INSERT INTO enrollment (sno, cno) VALUES ('S003', 'C01')")
    get_json(client.post(f"/api/drills/{did}/a/commit"))
    get_json(client.post(f"/api/drills/{did}/a/begin"))
    a_exec(client, did, "INSERT INTO enrollment (sno, cno) VALUES ('S004', 'C03')")

    # 模拟重启：旧 Store 丢弃，新进程重新初始化
    app2 = _fresh_app(tmp_path)
    c2 = app2.test_client()
    detail = get_json(c2.get(f"/api/drills/{did}"))
    assert detail["drill"]["interrupted"] == 1
    assert detail["session"] is None  # 连接未自动重开
    # 落盘状态：未提交的 S004/C03 已被 SQLite 自动回滚，已提交的 S003/C01 保留
    rows = [(r[0], r[1]) for r in detail["tables"]["enrollment"]["rows"]]
    assert ("S003", "C01") in rows
    assert ("S004", "C03") not in rows
    assert ("S004", "C02") in rows  # 种子里本来就有 S004 选 C02，不受影响

    # 选择“恢复当时进度”：连接重开，可继续演练
    get_json(c2.post(f"/api/drills/{did}/resume"))
    detail2 = get_json(c2.get(f"/api/drills/{did}"))
    assert detail2["session"] == {"a_in_tx": False, "b_in_tx": False}
    get_json(c2.post(f"/api/drills/{did}/a/begin"))
    get_json(c2.post(
        f"/api/drills/{did}/a/execute",
        json={"sql": "INSERT INTO enrollment (sno, cno) VALUES ('S005', 'C01')"}))
    get_json(c2.post(f"/api/drills/{did}/a/commit"))
    rows2 = [(r[0], r[1]) for r in
             get_json(c2.post(f"/api/drills/{did}/b/roster"))["rows"]]
    assert ("S003", "C01") in rows2 and ("S005", "C01") in rows2
    assert ("S004", "C03") not in rows2

    # 再重启一次后选择“从原节点重开”：练习库回到起点 9 条
    app3 = _fresh_app(tmp_path)
    c3 = app3.test_client()
    get_json(c3.post(f"/api/drills/{did}/restart"))
    detail3 = get_json(c3.get(f"/api/drills/{did}"))
    assert detail3["tables"]["enrollment"]["row_count"] == 9
    assert detail3["drill"]["interrupted"] == 0


def test_committed_branch_steps_reviewable_after_restart(client, tmp_path):
    bid = main_branch_id(client)
    get_json(client.post(
        f"/api/branches/{bid}/execute",
        json={"sql": "DELETE FROM enrollment WHERE sno='S006'"}))
    get_json(client.post(
        f"/api/branches/{bid}/execute",
        json={"sql": "INSERT INTO enrollment (sno, cno) VALUES ('S002', 'C05')"}))

    app2 = _fresh_app(tmp_path)
    c2 = app2.test_client()
    # 已提交的分支步骤仍可回看，且回看零重跑
    review = get_json(c2.get(f"/api/branches/{bid}/review/2"))
    assert review["rerun"] == 0
    rows = review["tables"]["enrollment"]["rows"]
    assert not any(r[0] == "S006" for r in rows)
    assert ["S002", "C05", None] in rows
    # 可在原分支继续续写
    r = get_json(c2.post(
        f"/api/branches/{bid}/execute",
        json={"sql": "UPDATE enrollment SET score=77 WHERE sno='S002' AND cno='C05'"}))
    assert r["seq"] == 3


def test_missing_practice_db_can_only_restart(client):
    bid = main_branch_id(client)
    did = create_drill(client, bid)["drill_id"]
    store = client.application.config["STORE"]
    # 模拟外部清理：直接删掉练习库，并把演练置为中断态
    store.shutdown()
    db_path = store._practice_db(did)
    db_path.unlink()
    store._recover_drills()

    detail = get_json(client.get(f"/api/drills/{did}"))
    assert detail["session"] is None
    assert detail.get("missing_db") is True
    # 恢复被拒绝，从原节点重开可以救回来
    fail_json(client.post(f"/api/drills/{did}/resume"))
    get_json(client.post(f"/api/drills/{did}/restart"))
    detail2 = get_json(client.get(f"/api/drills/{did}"))
    assert detail2["tables"]["enrollment"]["row_count"] == 9
    assert detail2["session"] is not None


def test_malformed_json_fields_return_400_not_500(client):
    bid = main_branch_id(client)
    # 语句为对象、数组、数字、null 时必须受控报错（400），不能抛 AttributeError（500）
    for bad in [{}, [], 123, True, None]:
        r = client.post(
            f"/api/branches/{bid}/execute", json={"sql": bad})
        assert r.status_code == 400, (bad, r.status_code)
    # 演练名称非法时回退为自动命名（200），不允许 500
    for bad in [{}, [], 123, True]:
        r = client.post(f"/api/branches/{bid}/drills/0", json={"name": bad})
        assert r.status_code == 200, (bad, r.status_code)
        assert r.get_json()["result"]["drill_id"]
    # 分叉名称非法（回退空串）-> 受控 400
    r = client.post(f"/api/branches/{bid}/fork/0", json={"name": ["x"]})
    assert r.status_code == 400
    did = create_drill(client, bid)["drill_id"]
    r = client.post(f"/api/drills/{did}/a/execute", json={"sql": ["DELETE"]})
    assert r.status_code == 400
    r = client.post(f"/api/drills/{did}/b/query", json={"sql": {"x": 1}})
    assert r.status_code == 400
    # 讲义 items 非数组
    r = client.post("/api/handouts", json={"title": "t", "items": "nope"})
    assert r.status_code == 400


def test_full_interleaved_classroom_demo(client):
    """完整课堂脚本：未提交不可见 -> 读事务冻结快照 -> 提交后刷新 -> 回滚。"""
    bid = main_branch_id(client)
    did = create_drill(client, bid, name="完整演示")["drill_id"]

    # 1. B 开读事务，冻结初始名单
    get_json(client.post(f"/api/drills/{did}/b/begin-read"))
    base = roster(b_roster(client, did))
    assert len(base) == 9

    # 2. A 开写事务连写两条（INSERT + UPDATE），未提交
    get_json(client.post(f"/api/drills/{did}/a/begin"))
    a_exec(client, did, "INSERT INTO enrollment (sno, cno) VALUES ('S003', 'C01')")
    a_exec(client, did,
           "UPDATE enrollment SET score=60 WHERE sno='S001' AND cno='C01'")

    # 3. B 在读事务内外都查：事务内是旧快照
    assert roster(b_roster(client, did)) == base
    get_json(client.post(f"/api/drills/{did}/b/end-read"))
    # 事务外（自动提交）同样看不到未提交内容
    assert roster(b_roster(client, did)) == base

    # 4. A 提交
    get_json(client.post(f"/api/drills/{did}/a/commit"))
    # 5. B 新查询看到新名单与新分数
    fresh = roster(b_roster(client, did))
    assert ("S003", "C01") in fresh
    detail = get_json(client.get(f"/api/drills/{did}"))
    s001 = [r for r in detail["tables"]["enrollment"]["rows"]
            if r[0] == "S001" and r[1] == "C01"][0]
    assert s001[2] == 60

    # 6. A 再开事务删除一条后回滚，名单回到上一次提交态
    get_json(client.post(f"/api/drills/{did}/a/begin"))
    a_exec(client, did, "DELETE FROM enrollment WHERE sno='S001'")
    get_json(client.post(f"/api/drills/{did}/a/rollback"))
    final = roster(b_roster(client, did))
    assert len([r for r in final if r[0] == "S001"]) == 2
    assert ("S003", "C01") in final
