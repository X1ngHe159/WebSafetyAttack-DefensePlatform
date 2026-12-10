from flask import Blueprint, abort, g, redirect, render_template, request, session, url_for

from auth import login_view, positive_id, role_required
from db import (RANGE_HOME_ENDPOINTS, deadline_epoch_ms, get_db, judge_submission,
                list_instances)
from judge import RESULTS


bp = Blueprint("team", __name__, url_prefix="/team")


def team_stats():
    return get_db().execute("SELECT * FROM v_scores WHERE team_id=?", (g.user["id"],)).fetchone()


@bp.route("/login", methods=["GET", "POST"])
def login():
    return login_view("team")


@bp.get("")
@role_required("team")
def index():
    running, closed = [], []
    for row in list_instances():
        item = dict(row)
        if item["archived_at"]:
            continue  # 重启前后被清空的实例不再出现在队伍端
        if item["status"] == "running":
            item["deadline_epoch_ms"] = deadline_epoch_ms(item["deadline"])
            running.append(item)
        elif item["settlement_id"] is not None:
            closed.append(item)
    return render_template("team/index.html", instances=running,
                           closed_instances=closed, stats=team_stats())


@bp.route("/submit", methods=["GET", "POST"])
@role_required("team")
def submit():
    selected_id = None
    feedback = None
    if request.method == "POST":
        selected_id = positive_id(request.form.get("instance_id"))
        if selected_id is None:
            abort(400, description="请选择要提交的实例。")
        if "flag" not in request.form:
            abort(400, description="缺少 Flag 输入框。")
        action = judge_submission(g.user["id"], selected_id, request.form["flag"].strip())
        if action is None:
            abort(400, description="找不到指定的实例。")
        session["judge_result"] = [selected_id, action]
        return redirect(url_for(".submit", instance_id=selected_id), code=303)
    elif "instance_id" in request.args:
        selected_id = positive_id(request.args.get("instance_id"))
        if selected_id is None:
            abort(400, description="实例编号无效。")
    result = session.pop("judge_result", None)
    if result and result[0] == selected_id:
        action = result[1]
        category, message = RESULTS[action]
        feedback = {"action": action, "category": category, "message": message}
    instances = list_instances(True)
    if selected_id is not None and not any(item["id"] == selected_id for item in instances):
        existing = get_db().execute("SELECT status FROM range_instances WHERE id=?",
                                    (selected_id,)).fetchone()
        if existing is None:
            abort(404, description="找不到指定的实例。")
        if feedback is None:
            feedback = {"action": "CLOSED", "category": "warning",
                        "message": "指定的实例已关闭，请选择进行中的实例。"}
        selected_id = None
    if selected_id is None:
        selected_id = instances[0]["id"] if instances else None
    selected_entry = None
    for item in instances:
        if item["id"] == selected_id:
            endpoint = RANGE_HOME_ENDPOINTS.get(item["code"])
            if endpoint is not None:
                selected_entry = url_for(endpoint, instance_id=selected_id)
            break
    return render_template("team/submit.html", instances=instances, selected_id=selected_id,
                           selected_entry=selected_entry, stats=team_stats(),
                           feedback=feedback)
