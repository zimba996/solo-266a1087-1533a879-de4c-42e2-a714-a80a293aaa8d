"""Flask 路由：演练页 + 发布/快照/试读 API + 在线地图与组副本文件服务。"""
from __future__ import annotations

import json
import os

from flask import Flask, jsonify, render_template, request, send_file

from . import config, storage
from .engine import DrillEngine, DrillError


def create_app() -> Flask:
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    app.json.ensure_ascii = False
    engine = DrillEngine()
    app.extensions["drill_engine"] = engine

    # ------------------------------------------------------------------ #
    # 页面与健康检查
    # ------------------------------------------------------------------ #
    @app.get("/")
    def index_page():
        return render_template("index.html")

    @app.get("/api/health")
    def health():
        return jsonify({
            "ok": True,
            "service": "map-snapshot-drill",
            "tiles_root": str(config.TILES_ROOT),
            "index_root": str(config.INDEX_ROOT),
            "state_dir": str(config.STATE_DIR),
        })

    # ------------------------------------------------------------------ #
    # 总状态
    # ------------------------------------------------------------------ #
    @app.get("/api/state")
    def api_state():
        return jsonify(engine.state())

    @app.post("/api/settings")
    def api_settings():
        body = request.get_json(silent=True) or {}
        settings = engine.update_settings(body)
        return jsonify({"ok": True, "settings": settings})

    # ------------------------------------------------------------------ #
    # 发布新版地图（写两个 PVC）
    # ------------------------------------------------------------------ #
    @app.post("/api/publish")
    def api_publish():
        body = request.get_json(silent=True) or {}
        slow_ms = body.get("slow_ms", 0)
        record = engine.publish(slow_ms=slow_ms)
        return jsonify({"ok": True, "publish": record}), 201

    # ------------------------------------------------------------------ #
    # 双卷快照组
    # ------------------------------------------------------------------ #
    @app.post("/api/groups")
    def api_create_group():
        body = request.get_json(silent=True) or {}
        group = engine.create_group(body)
        return jsonify({"ok": True, "group": group}), 201

    @app.get("/api/groups")
    def api_list_groups():
        return jsonify({"groups": engine.state()["groups"]})

    @app.get("/api/groups/<gid>")
    def api_get_group(gid: str):
        return jsonify({"group": engine.get_group(gid)})

    @app.get("/api/groups/<gid>/trial-read")
    def api_trial_read(gid: str):
        bundle = engine.trial_read(gid)
        return jsonify({"ok": True, "trial_read": bundle})

    @app.get("/api/groups/<gid>/index")
    def api_group_index(gid: str):
        path = engine.group_index_path(gid)
        return send_file(path, mimetype="application/json; charset=utf-8")

    @app.get("/api/groups/<gid>/tiles/<path:rel>")
    def api_group_tile(gid: str, rel: str):
        path = engine.group_tile_path(gid, rel)
        return send_file(path, mimetype="image/png", max_age=0)

    # ------------------------------------------------------------------ #
    # 在线地图服务：始终读两个 PVC 的当前发布
    # ------------------------------------------------------------------ #
    @app.get("/api/live/index")
    def api_live_index():
        pointer = storage.read_current(config.INDEX_ROOT)
        if pointer is None:
            return jsonify({"ok": False, "error_code": "no_publish"}), 404
        manifest_path = config.INDEX_ROOT / pointer["index_path"]
        if not manifest_path.is_file():
            return jsonify({"ok": False, "error_code": "index_missing"}), 404
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        return jsonify({"ok": True, "pointer": pointer, "index": manifest})

    @app.get("/api/live/tiles/<path:rel>")
    def api_live_tile(rel: str):
        resolved = storage.resolve_live_tile(rel)
        if resolved is None:
            return jsonify({"ok": False, "error_code": "tile_not_found"}), 404
        _version, path = resolved
        return send_file(path, mimetype="image/png", max_age=0)

    # ------------------------------------------------------------------ #
    # 错误处理
    # ------------------------------------------------------------------ #
    @app.errorhandler(DrillError)
    def handle_drill_error(exc: DrillError):
        return jsonify({"ok": False, "error": str(exc), "error_code": exc.code}), exc.status

    @app.errorhandler(404)
    def handle_404(exc):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "not found", "error_code": "not_found"}), 404
        return jsonify({"ok": False, "error": "not found"}), 404

    @app.errorhandler(405)
    def handle_405(exc):
        return jsonify({"ok": False, "error": "method not allowed", "error_code": "method_not_allowed"}), 405

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host=config.HOST, port=config.PORT, threaded=True)
