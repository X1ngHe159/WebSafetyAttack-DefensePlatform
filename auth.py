from functools import wraps
import hmac
import secrets

from flask import abort, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from db import get_db


def load_user():
    g.user = None
    user_id = session.get("user_id")
    if user_id is not None:
        g.user = get_db().execute(
            "SELECT id,username,role,team_name FROM users WHERE id=?", (user_id,)
        ).fetchone()


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(32)
    return session["csrf_token"]


def validate_csrf():
    if request.method != "POST":
        return
    # AI 网关是“第三方服务”接口，用 Bearer 密钥认证，不走页面会话的 CSRF。
    if request.blueprint == "clinic_provider":
        return
    token = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    if not expected or not token.isascii() or not hmac.compare_digest(expected, token):
        abort(400, description="表单已失效，请返回页面刷新后重试。")


def role_required(role):
    def decorator(view):
        @wraps(view)
        def protected(*args, **kwargs):
            if g.user is None:
                return redirect(url_for(f"{role}.login"))
            if g.user["role"] != role:
                abort(403, description="当前账号没有访问此页面的权限。")
            return view(*args, **kwargs)
        return protected
    return decorator


def login_view(role):
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        row = get_db().execute("SELECT * FROM users WHERE username=? AND role=?",
                               (username, role)).fetchone()
        if row and len(password) <= 512 and check_password_hash(row["password_hash"], password):
            session.clear()
            session["user_id"] = row["id"]
            return redirect(url_for(f"{role}.index"))
        flash("账号或口令错误，请核对后重试。", "danger")
    return render_template("login.html", role=role)


def positive_id(raw):
    # SQLite 有符号整数上限为 2^63−1。
    try:
        value = int(raw)
    except (ValueError, TypeError):
        return None
    return value if 0 < value <= 9223372036854775807 else None
