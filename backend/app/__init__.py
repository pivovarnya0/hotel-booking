
import json
import logging
import threading
import time
import uuid

from flask import Flask, Response, g, jsonify, request

from .config import Config
from .db import INTEGRITY_ERRORS, close_db
from .util import ApiError

log = logging.getLogger("hotel")
_rate, _rate_lock = {}, threading.Lock()


def _setup_logging():
    logging.basicConfig(level=Config.LOG_LEVEL, format="%(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


def create_app():
    _setup_logging()
    app = Flask(__name__)
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    app.teardown_appcontext(close_db)

    @app.before_request
    def _before():
        g.t0, g.request_id = time.time(), uuid.uuid4().hex[:12]
        if request.path.startswith("/api/") and Config.RATE_LIMIT_PER_MIN:     #rate limit по IP
            ip = request.headers.get("X-Forwarded-For", request.remote_addr)
            minute = int(time.time() // 60)
            with _rate_lock:
                m, n = _rate.get(ip, (minute, 0))
                n = n + 1 if m == minute else 1
                _rate[ip] = (minute, n)
            if n > Config.RATE_LIMIT_PER_MIN:
                raise ApiError(429, "RATE_LIMITED", "Too many requests")

    @app.after_request
    def _after(resp):
        resp.headers["X-Request-ID"] = getattr(g, "request_id", "-")
        if request.path.startswith("/api/"):
            log.info(json.dumps({"event": "request", "id": getattr(g, "request_id", "-"), "method": request.method,
                                 "path": request.path, "status": resp.status_code,
                                 "ms": round((time.time() - getattr(g, "t0", time.time())) * 1000, 1),
                                 "user": (g.get("user") or {}).get("user_id")}))
        return resp

    @app.errorhandler(ApiError)
    def _api_error(e):
        return jsonify({"error": {"code": e.code, "message": e.message}}), e.status

    def _integrity(e):
        log.warning(json.dumps({"event": "integrity_error", "error": str(e)}))
        return jsonify({"error": {"code": "CONFLICT", "message": "Data conflict"}}), 409

    for exc in INTEGRITY_ERRORS:
        app.register_error_handler(exc, _integrity)

    @app.errorhandler(404)
    def _404(e):
        return jsonify({"error": {"code": "NOT_FOUND", "message": "Resource not found"}}), 404

    @app.errorhandler(405)
    def _405(e):
        return jsonify({"error": {"code": "METHOD_NOT_ALLOWED", "message": "Method not allowed"}}), 405

    @app.errorhandler(Exception)
    def _500(e):
        log.exception("unhandled error")
        return jsonify({"error": {"code": "INTERNAL_ERROR", "message": "Internal server error"}}), 500

    from .routes import admin, guest, manager, public
    for m in (public, guest, manager, admin):
        app.register_blueprint(m.bp)

    @app.get("/api/openapi.json")
    def openapi():
        """Автогенерируемая OpenAPI-спецификация (по зарегистрированным маршрутам)"""
        return jsonify(build_openapi(app))

    @app.get("/docs")
    def docs():
        return Response(
            '<!doctype html><html><head><meta charset="utf-8"><title>Hotel Booking API</title>'
            '<link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css"></head><body>'
            '<div id="ui"></div><script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"></script>'
            '<script>SwaggerUIBundle({url:"/api/openapi.json",dom_id:"#ui"})</script></body></html>',
            mimetype="text/html")

    if Config.RUN_WORKERS:
        from .services import start_workers
        start_workers()
    return app


def build_openapi(app):
    import re
    paths = {}
    for rule in app.url_map.iter_rules():
        if not rule.rule.startswith("/api/") or rule.rule == "/api/openapi.json":
            continue
        view = app.view_functions[rule.endpoint]
        path = re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", rule.rule)
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            params = [{"name": p, "in": "path", "required": True, "schema": {"type": "integer"}}
                      for p in re.findall(r"<(?:\w+:)?(\w+)>", rule.rule)]
            paths.setdefault(path, {})[method.lower()] = {
                "summary": (view.__doc__ or "").strip().split("\n")[0],
                "tags": [path.split("/")[2] if len(path.split("/")) > 2 else "api"],
                "parameters": params,
                "security": [{"bearerAuth": []}] if getattr(view, "__wrapped__", None) else [],
                "responses": {"200": {"description": "OK"}}}
    return {"openapi": "3.0.3", "info": {
                "title": "Hotel Booking — система бронирования отелей",
                "version": "1.0.0",
                "description": "API проекта для поиска отелей, просмотра номеров, бронирования, оплаты и управления аккаунтами."
            },
            "components": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer",
                                                              "bearerFormat": "JWT"}}},
            "paths": dict(sorted(paths.items()))}
