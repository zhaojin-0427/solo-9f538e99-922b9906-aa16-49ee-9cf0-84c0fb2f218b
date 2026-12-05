"""Flask 应用：页面路由与 JSON API。"""
from __future__ import annotations

import json
import os

from flask import Flask, abort, jsonify, redirect, render_template, request, url_for

from .database import SQLError
from .store import Store


def _str_field(payload: dict, key: str, default: str = "") -> str:
    """从 JSON 负载取字符串字段；非字符串（dict/list/数字等）一律回退默认值，
    避免下游 .strip() 抛出 AttributeError 变成 500。"""
    value = payload.get(key, default)
    return value if isinstance(value, str) else default


def create_app() -> Flask:
    app = Flask(__name__)
    store = Store()
    app.config["STORE"] = store

    # ------------------------------------------------------------------
    # 页面
    # ------------------------------------------------------------------
    @app.get("/")
    def index():
        branches = store.list_branches()
        selected = request.args.get("branch")
        if not selected and branches:
            selected = branches[0]["id"]
        steps = store.list_steps(selected) if selected else []
        current = store.current_state(selected) if selected else None
        stats = store.stats()
        return render_template(
            "index.html",
            branches=branches,
            selected=selected,
            steps=steps,
            current=current,
            stats=stats,
        )

    @app.get("/review/<branch_id>/<int:seq>")
    def review_page(branch_id: str, seq: int):
        data = store.review(branch_id, seq)
        branch = store.get_branch(branch_id)
        branches = store.list_branches()
        return render_template(
            "review.html",
            data=data,
            branch=branch,
            branches=branches,
            seq=seq,
        )

    @app.get("/handouts")
    def handouts_page():
        handouts = store.list_handouts()
        branches = store.list_branches()
        # 给前端挑选用：各分支的 SELECT 步骤
        select_steps = []
        for b in branches:
            for s in store.list_steps(b["id"]):
                if s["action"] == "SELECT":
                    select_steps.append({
                        "branch_id": b["id"],
                        "branch_name": b["name"],
                        "seq": s["seq"],
                        "sql": s["sql"],
                    })
        return render_template(
            "handouts.html",
            handouts=handouts,
            select_steps=select_steps,
        )

    @app.get("/handouts/<handout_id>")
    def handout_detail_page(handout_id: str):
        data = store.get_handout(handout_id)
        return render_template("handout.html", data=data)

    @app.get("/stats")
    def stats_page():
        return render_template("stats.html", stats=store.stats())

    # ------------------------------------------------------------------
    # 事务演练页面
    # ------------------------------------------------------------------
    @app.get("/drills")
    def drills_page():
        return render_template(
            "drills.html",
            drills=store.list_drills(),
            branches=store.list_branches())

    @app.get("/drills/<drill_id>")
    def drill_page(drill_id: str):
        data = store.drill_detail(drill_id)
        return render_template("drill.html", data=data)

    # ------------------------------------------------------------------
    # JSON API
    # ------------------------------------------------------------------
    @app.post("/api/branches/<branch_id>/execute")
    def api_execute(branch_id: str):
        sql = _str_field(request.json or {}, "sql")
        try:
            result = store.execute_step(branch_id, sql)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": result})

    @app.post("/api/branches/<branch_id>/fork/<int:seq>")
    def api_fork(branch_id: str, seq: int):
        name = _str_field(request.json or {}, "name")
        try:
            result = store.fork(branch_id, seq, name)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": result})

    @app.get("/api/branches/<branch_id>/review/<int:seq>")
    def api_review(branch_id: str, seq: int):
        try:
            result = store.review(branch_id, seq)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        # step 是 sqlite3.Row 转的 dict，已可序列化
        result["step"].pop("snapshot_path", None)
        return jsonify({"ok": True, "result": result})

    @app.post("/api/handouts")
    def api_create_handout():
        payload = request.json or {}
        try:
            result = store.create_handout(
                _str_field(payload, "title"),
                payload.get("items", []),
            )
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": result})

    @app.get("/api/stats")
    def api_stats():
        return jsonify({"ok": True, "result": store.stats()})

    # ---- 事务演练 API ----
    @app.post("/api/branches/<branch_id>/drills/<int:seq>")
    def api_create_drill(branch_id: str, seq: int):
        name = _str_field(request.json or {}, "name")
        try:
            result = store.create_drill(branch_id, seq, name)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": result})

    @app.get("/api/drills/<drill_id>")
    def api_drill_detail(drill_id: str):
        try:
            return jsonify({"ok": True, "result": store.drill_detail(drill_id)})
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    @app.post("/api/drills/<drill_id>/resume")
    def api_drill_resume(drill_id: str):
        try:
            result = store.resume_drill(drill_id)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": result})

    @app.post("/api/drills/<drill_id>/restart")
    def api_drill_restart(drill_id: str):
        try:
            result = store.restart_drill(drill_id)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": result})

    @app.post("/api/drills/<drill_id>/finish")
    def api_drill_finish(drill_id: str):
        try:
            store.finish_drill(drill_id)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": {}})

    @app.post("/api/drills/<drill_id>/a/begin")
    def api_drill_a_begin(drill_id: str):
        try:
            store.drill_a_begin(drill_id)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": {}})

    @app.post("/api/drills/<drill_id>/a/execute")
    def api_drill_a_execute(drill_id: str):
        sql = _str_field(request.json or {}, "sql")
        try:
            result = store.drill_a_execute(drill_id, sql)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": result})

    @app.post("/api/drills/<drill_id>/a/commit")
    def api_drill_a_commit(drill_id: str):
        try:
            store.drill_a_commit(drill_id)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": {}})

    @app.post("/api/drills/<drill_id>/a/rollback")
    def api_drill_a_rollback(drill_id: str):
        try:
            store.drill_a_rollback(drill_id)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": {}})

    @app.post("/api/drills/<drill_id>/b/begin-read")
    def api_drill_b_begin_read(drill_id: str):
        try:
            store.drill_b_begin_read(drill_id)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": {}})

    @app.post("/api/drills/<drill_id>/b/end-read")
    def api_drill_b_end_read(drill_id: str):
        try:
            store.drill_b_end_read(drill_id)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": {}})

    @app.post("/api/drills/<drill_id>/b/query")
    def api_drill_b_query(drill_id: str):
        sql = _str_field(request.json or {}, "sql")
        try:
            result = store.drill_b_query(drill_id, sql)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": result})

    @app.post("/api/drills/<drill_id>/b/roster")
    def api_drill_b_roster(drill_id: str):
        try:
            result = store.drill_b_roster(drill_id)
        except SQLError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "result": result})

    @app.errorhandler(404)
    def not_found(_err):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "资源不存在"}), 404
        return render_template("error.html", message="页面不存在"), 404

    @app.errorhandler(SQLError)
    def handle_sql_error(err):
        # 页面路由抛出的受控业务错误（如讲义/分支不存在）按 404 展示
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": str(err)}), 400
        return render_template("error.html", message=str(err)), 404

    @app.errorhandler(500)
    def server_error(err):
        app.logger.exception("服务器错误: %s", err)
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "服务器内部错误"}), 500
        return render_template("error.html", message="服务器内部错误"), 500

    @app.template_filter("prettyjson")
    def pretty_json(value):
        return json.dumps(value, ensure_ascii=False, indent=2)

    @app.template_filter("fmt_bytes")
    def fmt_bytes(value: int) -> str:
        units = ["B", "KB", "MB", "GB"]
        size = float(value)
        for unit in units:
            if size < 1024 or unit == units[-1]:
                return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
            size /= 1024
        return f"{size:.1f} GB"

    @app.template_filter("dt")
    def fmt_dt(value: float) -> str:
        from datetime import datetime
        return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M:%S")

    return app
