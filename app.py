import os
from pathlib import Path

from flask import Flask, abort, redirect, render_template, request, session, url_for
from werkzeug.exceptions import HTTPException, SecurityError

import auth
from auth import positive_id
from blueprints import admin, clinic, clinic_provider, range1, team
from db import (RANGE_HOME_ENDPOINTS, close_db, get_db, get_settlement, hk_time,
                init_db, settle_expired_instances)
from range_data import KNOWLEDGE


def remain_text(seconds):
    if seconds is None:
        return "未设时限"
    seconds = int(seconds)
    if seconds <= 0:
        return "已到期"
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分"
    return f"{minutes:02d}:{secs:02d}"


def ranked_teams():
    return get_db().execute("SELECT team_name, score, solved FROM v_scores").fetchall()


def running_instances_count():
    return get_db().execute(
        "SELECT COUNT(*) FROM range_instances"
        " WHERE status='running' AND archived_at IS NULL"
    ).fetchone()[0]


def settle_expired():
    settle_expired_instances()


def create_app(config=None):
    from blueprints import admin, range1, team

    config = dict(config or {})
    instance_dir = config.get("INSTANCE_PATH") or os.environ.get("WEB_RANGE_INSTANCE_PATH")
    if instance_dir:
        instance_dir = str(Path(instance_dir).resolve())
    # 公网部署（反向代理/隧道）时，用环境变量补充受信任主机与 Secure Cookie：
    #   WEB_RANGE_TRUSTED_HOSTS=.trycloudflare.com,example.com
    #   WEB_RANGE_COOKIE_SECURE=1
    # 默认仍只信任本机回环地址，本地运行保持 HTTP 可用。
    trusted_hosts = ["127.0.0.1", "localhost"]
    for host in os.environ.get("WEB_RANGE_TRUSTED_HOSTS", "").split(","):
        host = host.strip().lower()
        if host and host not in trusted_hosts:
            trusted_hosts.append(host)
    cookie_secure = os.environ.get("WEB_RANGE_COOKIE_SECURE", "").strip().lower() in {
        "1", "true", "yes", "on"
    }
    app = Flask(__name__, instance_path=instance_dir)
    app.config.from_mapping(
        SESSION_COOKIE_NAME="web_range_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=cookie_secure,
        TRUSTED_HOSTS=trusted_hosts,
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    )
    app.config.update(config)
    app.teardown_appcontext(close_db)
    with app.app_context():
        key = init_db()
        if not app.secret_key:
            app.secret_key = key
    app.before_request(auth.load_user)
    app.before_request(auth.validate_csrf)
    app.before_request(settle_expired)
    app.jinja_env.globals["csrf_token"] = auth.csrf_token
    app.jinja_env.globals["ranked_teams"] = ranked_teams
    app.jinja_env.globals["knowledge"] = KNOWLEDGE

    def range_entry(row):
        """实例列表里的“进入实例”入口：按靶场代码跳到对应靶场首页。"""
        code = row["code"] if "code" in row.keys() else row["range_code"]
        endpoint = RANGE_HOME_ENDPOINTS.get(code)
        if endpoint is None:
            return "#"
        return url_for(endpoint, instance_id=row["id"])

    app.jinja_env.globals["range_entry"] = range_entry
    app.jinja_env.filters["hk_time"] = hk_time
    app.jinja_env.filters["remain_text"] = remain_text
    app.register_blueprint(admin.bp)
    app.register_blueprint(team.bp)
    app.register_blueprint(range1.bp)
    app.register_blueprint(clinic.bp)
    app.register_blueprint(clinic_provider.bp)

    @app.errorhandler(HTTPException)
    def http_error(error):
        # 无效主机的请求没有可用于构造导航链接的 URL 适配器。
        if isinstance(error, SecurityError):
            return "请求主机无效。", 400
        titles = {
            400: "请求中的信息无效，请核对后重试。",
            403: "当前账号无权访问此页面。",
            404: "找不到请求的页面或记录。",
            405: "当前页面不支持此操作。",
            409: "数据状态已变更，请返回后刷新。",
            410: "该实例已关闭。",
            413: "提交的数据太大，请缩小文件后重试。",
            500: "平台暂时无法处理请求，请查看本机服务日志。",
        }
        message = error.description
        if message == type(error).description:
            message = titles.get(error.code, "平台无法完成此请求。")
        response = error.get_response()
        response.set_data(render_template("error.html", code=error.code, message=message))
        return response

    @app.after_request
    def headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; "
            "base-uri 'self'; form-action 'self'"
        )
        if response.mimetype == "text/html":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def home():
        return render_template("index.html", rows=ranked_teams(), running_count=running_instances_count())

    @app.get("/scoreboard")
    def scoreboard():
        return render_template("scoreboard.html")

    @app.get("/scoreboard/live")
    def scoreboard_live():
        view = request.args.get("view", "table")
        if view not in {"table", "summary"}:
            abort(400)
        running_count = running_instances_count() if view == "summary" else None
        return render_template("_rankings.html", score_view=view, running_count=running_count)

    @app.get("/settlement/<int:instance_id>")
    def settlement(instance_id):
        if not positive_id(instance_id):
            abort(404)
        data = get_settlement(instance_id)
        if data is None:
            abort(404, description="该实例还没有结算结果。")
        header, rows = data
        return render_template("settlement.html", settlement=header, rows=rows)

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("home"))

    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")), debug=False)
