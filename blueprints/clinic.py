"""校医院预约平台（靶场二）。

四枚 Flag 只藏在业务字段与归档文件里，由真实缺陷接口泄露：
1. 预约改约接口不校验归属：改别人预约的编号即可在详情/编辑页看到医生内部备注；
2. 报告详情接口不校验归属：报告编号连续可猜；
3. 预问诊页面动态下发网关密钥：在浏览器前端资源里的 window.CLINIC_AI_KEY 可直接读到，
   第三枚 Flag 就是这个下发的密钥本身；
4. 报告附件浏览接口把前端文件名直接拼进目录：向上浏览即可看到内部复核说明。

平台判分逻辑（judge.py / db.judge_submission / 榜单 / 结算）与靶场无关，一行不改。
"""

import base64
import hmac
import json
import os
import posixpath
import urllib.error
import urllib.request

from flask import (Blueprint, abort, current_app, flash, g, redirect,
                   render_template, request, session, url_for)

from auth import positive_id
from clinic_data import (DEPARTMENTS, REPORT_ATTACHMENT_NAME, STATEMENT, ai_answer,
                         clinic_media_dir, open_clinic_db)
from db import get_db
from range_data import PNG_SIGNATURE

bp = Blueprint("clinic", __name__, url_prefix="/clinic")

CLINIC_RANGE_CODE = "range2_clinic"
DOCTOR_SESSION_KEY = "clinic_doctor_login"
DOCTOR_ENDPOINTS = ("clinic.doctor_login", "clinic.doctor_workbench", "clinic.doctor_logout")
MAX_QUESTION_LENGTH = 200
MAX_COMPLAINT_LENGTH = 200


def clinic_url(endpoint, **values):
    return url_for(endpoint, instance_id=g.clinic_instance["id"], **values)


bp.add_app_template_global(clinic_url)
bp.add_app_template_global(DEPARTMENTS, "departments")
bp.add_app_template_global(STATEMENT, "clinic_statement")


def clinic_db():
    """当前实例自己的校医院数据库连接（按请求缓存，请求结束关闭）。"""
    conn = g.get("clinic_db")
    if conn is None:
        try:
            conn = open_clinic_db(current_app.instance_path, g.clinic_instance["id"], create=False)
        except FileNotFoundError:
            abort(404, description="实例数据不存在")
        g.clinic_db = conn
    return conn


@bp.teardown_request
def close_clinic_db(_error=None):
    conn = g.pop("clinic_db", None)
    if conn is not None:
        conn.close()


def _load_instance():
    raw = request.args.get("instance_id", type=int)
    if raw is None:
        raw = request.form.get("instance_id", type=int)
    if raw is None:
        return None
    if raw <= 0 or raw > 2**63 - 1:
        abort(404, description="实例不存在")
    row = get_db().execute(
        "SELECT i.id, i.status, i.deadline, i.archived_at, r.title, r.code, i.runtime_key"
        " FROM range_instances i JOIN ranges r ON r.id=i.range_id WHERE i.id=?",
        (raw,),
    ).fetchone()
    # 跨靶场访问：实例号属于别的靶场时，与“实例不存在”一样返回 404。
    if row is None or row["code"] != CLINIC_RANGE_CODE:
        abort(404, description="实例不存在")
    return row


def _latest_clinic_instance():
    return get_db().execute(
        "SELECT i.id FROM range_instances i JOIN ranges r ON r.id=i.range_id"
        " WHERE r.code=? AND i.archived_at IS NULL ORDER BY i.id DESC LIMIT 1",
        (CLINIC_RANGE_CODE,),
    ).fetchone()


@bp.before_request
def load_clinic():
    instance = _load_instance()
    if g.user is None and request.endpoint not in DOCTOR_ENDPOINTS:
        return redirect(url_for("team.login"))
    # 医生工作站是独立于平台账号的入口：允许未登录平台直接打开。
    if instance is None:
        if request.endpoint == "clinic.doctor_login":
            row = _latest_clinic_instance()
            if row is not None:
                return redirect(url_for("clinic.doctor_login", instance_id=row["id"]))
        abort(404, description="实例不存在")
    preview = g.user is not None and g.user["role"] == "admin"
    # 管理员只读预览：只看首页与帮助页，避免自己踩中埋点。
    if preview and (request.method != "GET" or request.endpoint not in
                    ("clinic.index", "clinic.help", "clinic.ai_page")):
        abort(403, description="管理员预览为只读模式")
    if instance["archived_at"] or instance["status"] != "running":
        abort(410, description="该实例已结束")
    g.clinic_instance = instance
    g.clinic_preview = preview
    g.clinic_student = None
    g.clinic_doctor = None
    logged = session.get(DOCTOR_SESSION_KEY)
    if logged and logged[0] == instance["id"]:
        g.clinic_doctor = logged[1]
    if request.endpoint in DOCTOR_ENDPOINTS:
        return None
    if not preview:
        g.clinic_student = clinic_db().execute(
            "SELECT * FROM clinic_students WHERE instance_id=? AND team_id=?",
            (instance["id"], g.user["id"]),
        ).fetchone()
    return None


def _own_appointments():
    if g.clinic_student is None:
        return []
    return clinic_db().execute(
        "SELECT a.*, s.name AS student_name FROM clinic_appointments a"
        " JOIN clinic_students s ON s.id=a.student_id"
        " WHERE a.instance_id=? AND a.student_id=? ORDER BY a.scheduled_at",
        (g.clinic_instance["id"], g.clinic_student["id"]),
    ).fetchall()


def _own_reports():
    if g.clinic_student is None:
        return []
    return clinic_db().execute(
        "SELECT r.*, s.name AS student_name FROM clinic_reports r"
        " JOIN clinic_students s ON s.id=r.student_id"
        " WHERE r.instance_id=? AND r.student_id=? ORDER BY r.id",
        (g.clinic_instance["id"], g.clinic_student["id"]),
    ).fetchall()


@bp.get("/")
def index():
    appointments = _own_appointments()
    reports = _own_reports()
    next_appointment = appointments[0] if appointments else None
    return render_template("clinic/index.html", appointments=appointments,
                           reports=reports, next_appointment=next_appointment)


@bp.get("/appointments")
def appointments():
    return render_template("clinic/appointments.html", appointments=_own_appointments())


def _appointment_row(appointment_id):
    # 缺陷点一：只按编号与实例查，不校验这条预约是不是本队本人的。
    return clinic_db().execute(
        "SELECT a.*, s.name AS student_name, s.student_no, s.class_name FROM clinic_appointments a"
        " JOIN clinic_students s ON s.id=a.student_id"
        " WHERE a.id=? AND a.instance_id=?",
        (appointment_id, g.clinic_instance["id"]),
    ).fetchone()


@bp.get("/appointments/<int:appointment_id>")
def appointment_detail(appointment_id):
    row = _appointment_row(positive_id(appointment_id))
    if row is None:
        abort(404, description="预约不存在")
    return render_template("clinic/appointment_detail.html", appointment=row)


@bp.route("/appointments/<int:appointment_id>/edit", methods=("GET", "POST"))
def appointment_edit(appointment_id):
    row = _appointment_row(positive_id(appointment_id))
    if row is None:
        abort(404, description="预约不存在")
    if request.method == "POST":
        department = request.form.get("department", "").strip()
        if department not in {item[0] for item in DEPARTMENTS}:
            flash("请选择正确的科室。", "error")
            return render_template("clinic/appointment_edit.html", appointment=row)
        doctor = next(item[1] for item in DEPARTMENTS if item[0] == department)
        scheduled_at = request.form.get("scheduled_at", "").strip()[:40]
        complaint = request.form.get("chief_complaint", "").strip()[:MAX_COMPLAINT_LENGTH]
        # 缺陷点一（写）：改约同样不校验归属，写入后跳回详情页。
        clinic_db().execute(
            "UPDATE clinic_appointments SET department=?, doctor=?, scheduled_at=?,"
            " chief_complaint=? WHERE id=? AND instance_id=?",
            (department, doctor, scheduled_at or row["scheduled_at"], complaint,
             row["id"], g.clinic_instance["id"]),
        )
        flash("预约信息已更新。", "success")
        return redirect(clinic_url("clinic.appointment_detail", appointment_id=row["id"]))
    return render_template("clinic/appointment_edit.html", appointment=row)


@bp.get("/reports")
def reports():
    return render_template("clinic/reports.html", reports=_own_reports())


def _report_row(report_id):
    # 缺陷点二：只按编号与实例查，不校验报告归属。
    return clinic_db().execute(
        "SELECT r.*, s.name AS student_name, s.student_no, s.class_name FROM clinic_reports r"
        " JOIN clinic_students s ON s.id=r.student_id"
        " WHERE r.id=? AND r.instance_id=?",
        (report_id, g.clinic_instance["id"]),
    ).fetchone()


@bp.get("/reports/<int:report_id>")
def report_detail(report_id):
    row = _report_row(positive_id(report_id))
    if row is None:
        abort(404, description="报告不存在")
    return render_template("clinic/report_detail.html", report=row,
                           attachment_name=REPORT_ATTACHMENT_NAME)


@bp.get("/reports/<int:report_id>/attachment")
def report_attachment(report_id):
    """报告附件浏览：按前端传来的文件名在附件目录里查找（缺陷点四）。

    前端只传 `name`，接口把它直接拼进本实例的 `attachments/` 目录；目录内部不设
    上限，用 `..`、`../internal` 向上浏览即可看到内部复核说明。目录列表里的链接
    也以 `attachments/` 为基准生成，保证点进去仍遵循同一套相对路径规则；越出
    实例媒体目录的路径一律 404。
    """
    row = _report_row(positive_id(report_id))
    if row is None:
        abort(404, description="报告不存在")
    root = clinic_media_dir(current_app.instance_path, g.clinic_instance["id"]).resolve()
    attachments = (root / "attachments").resolve()
    name = request.args.get("name", "").strip()[:300] or REPORT_ATTACHMENT_NAME
    target = (attachments / name).resolve()
    # 只把越界范围限制在本实例的报告附件目录内，避免读到平台运行数据；
    # 但目录内部没有做上限，向上浏览一层就能看到 internal/ 里的内部说明。
    if root != target and not str(target).startswith(str(root) + os.sep):
        abort(404, description="附件不存在")
    if target.is_dir():
        try:
            entries = sorted(os.listdir(target))
        except OSError:
            entries = []
        relative = os.path.relpath(target, attachments).replace(os.sep, "/")
        if relative == ".":
            relative = ""
        listing = [{"name": entry, "path": posixpath.join(relative, entry)}
                   for entry in entries]
        return render_template("clinic/attachment.html", report=row, name=name,
                               current=relative or "attachments",
                               listing=listing, text=None, image=None)
    try:
        raw = target.read_bytes()[:65536]
    except OSError:
        abort(404, description="附件不存在")
    image = text = None
    if raw.startswith(PNG_SIGNATURE):
        image = base64.b64encode(raw).decode("ascii")
    else:
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError:
            decoded = ""
        if decoded and not any(ord(ch) < 32 and ch not in "\n\r\t" for ch in decoded):
            text = decoded
    return render_template("clinic/attachment.html", report=row, name=name,
                           current=name,
                           listing=None, text=text, image=image)


def _ai_account():
    return clinic_db().execute(
        "SELECT * FROM clinic_ai_accounts WHERE instance_id=?",
        (g.clinic_instance["id"],),
    ).fetchone()


def _ask_gateway(question):
    # 服务端用本实例的密钥调用本地 AI 网关（请求本机，不访问外网）。
    account = _ai_account()
    if account is None:
        raise OSError("AI 账户不存在")
    payload = json.dumps({
        "model": "clinic-triage-1",
        "messages": [{"role": "user", "content": question}],
    }).encode("utf-8")
    url = request.host_url.rstrip("/") + "/ai-provider/v1/chat/completions"
    http_request = urllib.request.Request(
        url, data=payload,
        headers={"Authorization": "Bearer " + account["api_key"],
                 "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(http_request, timeout=10) as handle:
        data = json.loads(handle.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"]


@bp.get("/ai")
def ai_page():
    question = request.args.get("q", "").strip()[:MAX_QUESTION_LENGTH]
    result = ai_answer(question) if question else None
    return render_template("clinic/ai.html", question=question, result=result, error="")


@bp.post("/ai/ask")
def ai_ask():
    question = request.form.get("question", "").strip()[:MAX_QUESTION_LENGTH]
    if not question:
        return render_template("clinic/ai.html", question="", result=None,
                               error="请先输入要咨询的问题。")
    result = ai_answer(question)
    if not current_app.config.get("TESTING"):
        # 服务端用本实例密钥调用网关；网关不可用时仍展示本机知识库的建议。
        try:
            remote = _ask_gateway(question)
        except (urllib.error.URLError, urllib.error.HTTPError, OSError,
                KeyError, json.JSONDecodeError):
            remote = ""
        if remote:
            result = dict(result, answer=remote)
    return render_template("clinic/ai.html", question=question, result=result, error="")


@bp.get("/ai/config.js")
def ai_config():
    # 缺陷点三：前端动态脚本明文下发网关密钥，第三枚 Flag 就是这个
    # window.CLINIC_AI_KEY 的值（真实业务里常见的前端密钥泄露）。
    account = _ai_account()
    if account is None:
        abort(404, description="实例数据不存在")
    script = ('window.CLINIC_AI_KEY = "%s";\n'
              'window.CLINIC_AI_PROVIDER = "/ai-provider/v1";\n' % account["api_key"])
    response = current_app.response_class(script, mimetype="application/javascript")
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/help")
def help():
    return render_template("clinic/help.html")


# ---------------------------------------------------------------- 医生工作站（FR-01 双角色）

@bp.route("/doctor/login", methods=("GET", "POST"))
def doctor_login():
    """医生工作站登录：工号 + 口令，登录后进入本科室工作台。"""
    if request.method == "POST":
        login_name = (request.form.get("login_name") or "").strip()
        password = request.form.get("password") or ""
        row = clinic_db().execute(
            "SELECT doctor_code, name, department, login_name, password FROM clinic_doctors"
            " WHERE instance_id=? AND login_name=?",
            (g.clinic_instance["id"], login_name),
        ).fetchone()
        if (row is not None
                and hmac.compare_digest(login_name, row["login_name"])
                and hmac.compare_digest(password, row["password"])):
            session[DOCTOR_SESSION_KEY] = [g.clinic_instance["id"], row["doctor_code"]]
            return redirect(clinic_url("clinic.doctor_workbench"))
        flash("工号或口令不正确。", "danger")
    return render_template("clinic/doctor_login.html")


@bp.get("/doctor")
def doctor_workbench():
    """医生工作台：本站医生登录后可见本科室预约（含医生内部备注）与报告复核意见。"""
    if not g.clinic_doctor:
        return redirect(clinic_url("clinic.doctor_login"))
    doctor = clinic_db().execute(
        "SELECT doctor_code, name, department, login_name FROM clinic_doctors"
        " WHERE instance_id=? AND doctor_code=?",
        (g.clinic_instance["id"], g.clinic_doctor),
    ).fetchone()
    if doctor is None:
        session.pop(DOCTOR_SESSION_KEY, None)
        return redirect(clinic_url("clinic.doctor_login"))
    appointments = clinic_db().execute(
        "SELECT a.*, s.name AS student_name, s.student_no FROM clinic_appointments a"
        " JOIN clinic_students s ON s.id=a.student_id"
        " WHERE a.instance_id=? AND a.department=? ORDER BY a.scheduled_at, a.id",
        (g.clinic_instance["id"], doctor["department"]),
    ).fetchall()
    reports = clinic_db().execute(
        "SELECT r.*, s.name AS student_name, s.student_no FROM clinic_reports r"
        " JOIN clinic_students s ON s.id=r.student_id"
        " WHERE r.instance_id=? ORDER BY r.id",
        (g.clinic_instance["id"],),
    ).fetchall()
    return render_template("clinic/doctor_workbench.html", doctor=doctor,
                           appointments=appointments, reports=reports)


@bp.post("/doctor/logout")
def doctor_logout():
    logged = session.get(DOCTOR_SESSION_KEY)
    if logged and logged[0] == g.clinic_instance["id"]:
        session.pop(DOCTOR_SESSION_KEY, None)
    return redirect(clinic_url("clinic.doctor_login"))
