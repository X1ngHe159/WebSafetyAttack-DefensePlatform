from flask import (Blueprint, abort, current_app, flash, g, redirect,
                   render_template, request, url_for)

from auth import login_view, positive_id, role_required
from clinic_data import list_doctors
from db import (DEFAULT_DURATION_MINUTES, close_instance, deadline_epoch_ms,
                delete_archived_instances, delete_instance, get_db, hk_time,
                list_instances, parse_duration, publish_instance)


bp = Blueprint("admin", __name__, url_prefix="/admin")
DURATION_PRESETS = (15, 30, 45, 60, 90)


@bp.route("/login", methods=["GET", "POST"])
def login():
    return login_view("admin")


@bp.get("")
@role_required("admin")
def index():
    instances = []
    for row in list_instances():
        item = dict(row)
        item["deadline_epoch_ms"] = deadline_epoch_ms(item["deadline"])
        # 校医院靶场：把医生工作站的工号与初始口令展示给管理员，便于课前分发。
        item["doctors"] = (list_doctors(current_app.instance_path, item["id"])
                           if item["code"] == "range2_clinic" else [])
        instances.append(item)
    return render_template("admin/index.html", instances=instances)


@bp.route("/publish", methods=["GET", "POST"])
@role_required("admin")
def publish():
    if request.method == "POST":
        range_id = positive_id(request.form.get("range_id"))
        choice = request.form.get("duration_minutes")
        if choice in (None, ""):
            duration = DEFAULT_DURATION_MINUTES
        elif choice == "custom":
            duration = parse_duration(request.form.get("custom_minutes"))
        else:
            duration = parse_duration(choice)
        if duration is None:
            abort(400, description="请填写 1 至 10080 之间的倒计时分钟数。")
        instance_id = publish_instance(range_id, g.user["id"], duration) if range_id else None
        if not instance_id:
            abort(400, description="请选择可发布的靶场。")
        deadline = get_db().execute(
            "SELECT deadline FROM range_instances WHERE id=?", (instance_id,)
        ).fetchone()["deadline"]
        flash(f"实例 #{instance_id} 已发布，倒计时 {duration} 分钟，"
              f"将于 {hk_time(deadline)} 到期，已生成 4 个 Flag。", "success")
        return redirect(url_for(".index"))
    ranges = get_db().execute("SELECT * FROM ranges ORDER BY id").fetchall()
    return render_template("admin/publish.html", ranges=ranges,
                           presets=DURATION_PRESETS, default_minutes=DEFAULT_DURATION_MINUTES)


@bp.post("/instance/<int:instance_id>/close")
@role_required("admin")
def close(instance_id):
    if not positive_id(instance_id):
        abort(404)
    if not close_instance(instance_id):
        abort(404, description="找不到此实例。")
    flash(f"实例 #{instance_id} 已关闭并结算，本场排名已固化，历史积分已保留。", "info")
    return redirect(url_for(".index"))


@bp.post("/instance/<int:instance_id>/delete")
@role_required("admin")
def delete(instance_id):
    """删除单个实例的全部记录（含进行中的、已归档的）。"""
    if not positive_id(instance_id):
        abort(404)
    if delete_instance(instance_id) is None:
        abort(404, description="找不到此实例。")
    flash(f"实例 #{instance_id} 及其全部记录已删除。", "info")
    return redirect(url_for(".index"))


@bp.post("/instances/clear-archived")
@role_required("admin")
def clear_archived():
    """一键删除全部历史（启动时已归档）实例。"""
    removed = delete_archived_instances()
    flash(f"已删除 {removed} 个历史实例。", "info")
    return redirect(url_for(".index"))
