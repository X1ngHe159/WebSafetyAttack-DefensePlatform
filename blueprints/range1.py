import base64
import hmac
import os
import sqlite3
from pathlib import Path

from flask import (Blueprint, abort, current_app, flash, g, redirect,
                   render_template, request, session, url_for)

from auth import positive_id
from db import get_db
from range_data import (CATEGORIES, KNOWLEDGE, MAX_UPLOAD_BYTES, PNG_SIGNATURE,
                        REVIEWS, SEARCH_HISTORY, SELLERS, SHOP_NOTICES, open_shop_db,
                        png_size, recent_searches, record_search, sample_avatar,
                        seller_name, shop_media_dir, upload_dir)

bp = Blueprint("range1", __name__, url_prefix="/range1")

SHOP_RANGE_CODE = "range1_jd_shop"
MAX_QUERY_LENGTH = 80
MAX_LEGACY_QUERY_LENGTH = 200
BLOCKED_SQL_KEYWORDS = ("drop", "delete", "insert", "update", "alter", "attach",
                        "detach", "vacuum", "pragma", "reindex", "create")
MERCHANT_SESSION_KEY = "shop_merchant_login"


def shop_url(endpoint, **values):
    return url_for(endpoint, instance_id=g.shop_instance["id"], **values)


# 模板里统一用 shop_url(...) 生成带实例号的商城链接。
bp.add_app_template_global(shop_url)
bp.add_app_template_global(CATEGORIES, "categories")
bp.add_app_template_global(SELLERS, "sellers")
bp.add_app_template_global(SHOP_NOTICES, "shop_notices")
bp.add_app_template_global(KNOWLEDGE, "knowledge")
bp.add_app_template_global(seller_name)


@bp.context_processor
def search_history_context():
    """搜索框下拉里展示的“最近搜索”：按实例 + 当前队伍实时读取。"""
    instance = g.get("shop_instance")
    if instance is None or g.get("shop_preview") or g.get("user") is None:
        return {"search_history": SEARCH_HISTORY}
    try:
        conn = g.get("shop_db") or shop_db()
        terms = recent_searches(conn, instance["id"], g.user["id"])
    except (sqlite3.Error, FileNotFoundError):
        terms = list(SEARCH_HISTORY)
    return {"search_history": terms}


def shop_db():
    """当前实例自己的商城数据库连接（每个实例一份，按请求缓存，请求结束关闭）。

    商城业务数据与平台库分开存放，旧版搜索的注入也只能读到本实例的数据。
    """
    conn = g.get("shop_db")
    if conn is None:
        try:
            conn = open_shop_db(current_app.instance_path, g.shop_instance["id"], create=False)
        except FileNotFoundError:
            abort(404, description="实例数据不存在")
        g.shop_db = conn
    return conn


@bp.teardown_request
def close_shop_db(_error=None):
    conn = g.pop("shop_db", None)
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
    if row is None or row["code"] != SHOP_RANGE_CODE:
        abort(404, description="实例不存在")
    return row


@bp.before_request
def load_shop():
    instance = _load_instance()
    if g.user is None:
        return redirect(url_for("team.login"))
    if instance is None:
        abort(404, description="实例不存在")
    preview = g.user["role"] == "admin"
    # 管理员只读预览：只允许看目录与商品详情，不进入任何业务接口，避免自己踩中埋点。
    if preview and (request.method != "GET" or request.endpoint not in
                    ("range1.index", "range1.product")):
        abort(403, description="管理员预览为只读模式")
    if instance["archived_at"] or instance["status"] != "running":
        abort(410, description="该实例已结束")
    g.shop_instance = instance
    g.shop_preview = preview
    g.shop_merchant = None
    logged = session.get(MERCHANT_SESSION_KEY)
    if logged and logged[0] == instance["id"]:
        g.shop_merchant = logged[1]
    g.shop_orders = ()
    g.shop_order = None
    if preview:
        return None
    conn = shop_db()
    g.shop_orders = conn.execute(
        "SELECT o.id, o.product_id, o.quantity, o.status, o.buyer_name, p.name AS product_name"
        " FROM shop_orders o JOIN shop_products p ON p.id=o.product_id"
        " WHERE o.instance_id=? AND o.team_id=? ORDER BY o.id", (instance["id"], g.user["id"]),
    ).fetchall()
    g.shop_order = g.shop_orders[0] if g.shop_orders else None
    return None


@bp.get("/")
def index():
    conn = shop_db()
    query = (request.args.get("q") or "").strip()[:MAX_QUERY_LENGTH]
    category = request.args.get("category") or ""
    if category and category not in CATEGORIES:
        abort(404, description="分类不存在")
    products = catalog_products(conn, g.shop_instance["id"], query, category)
    # 搜索成功后记录为当前队伍的最近搜索（管理员只读预览不记录）。
    if query and not g.shop_preview:
        record_search(conn, g.shop_instance["id"], g.user["id"], query)
    return render_template("range1/index.html", products=products, query=query,
                           category=category, categories=CATEGORIES, flag=None)


def catalog_products(conn, instance_id, query, category):
    sql = "SELECT id, name, category, description, price_cents FROM shop_products"
    clauses, params = [], []
    if query:
        clauses.append("(instr(name, ?) > 0 OR instr(description, ?) > 0)")
        params.extend((query, query))
    if category:
        clauses.append("category = ?")
        params.append(category)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    return conn.execute(sql + " ORDER BY id", params).fetchall()


@bp.get("/product/<int:product_id>")
def product(product_id):
    if not positive_id(product_id):
        abort(404)
    conn = shop_db()
    row = conn.execute("SELECT id, name, category, description, price_cents"
                       " FROM shop_products WHERE id=?", (product_id,)).fetchone()
    if row is None:
        abort(404, description="商品不存在")
    reviewer, review_body = REVIEWS.get(product_id, (None, ""))
    comments = []
    for item in conn.execute(
            "SELECT team_id, body, id FROM shop_comments"
            " WHERE instance_id=? AND product_id=? ORDER BY id DESC",
            (g.shop_instance["id"], product_id)):
        owner = get_db().execute("SELECT team_name FROM users WHERE id=?",
                                 (item["team_id"],)).fetchone()
        comments.append({"body": item["body"], "id": item["id"],
                         "team_name": owner["team_name"] if owner else "队伍"})
    return render_template("range1/product.html", product=row, review_body=review_body,
                           reviewer=reviewer, comments=comments)


@bp.post("/product/<int:product_id>/comment")
def comment(product_id):
    if not positive_id(product_id):
        abort(404)
    body = (request.form.get("body") or "").strip()
    if not 1 <= len(body) <= 300:
        flash("评论请控制在 1–300 字。", "danger")
        return redirect(shop_url("range1.product", product_id=product_id))
    conn = shop_db()
    conn.execute("INSERT INTO shop_comments(instance_id, team_id, product_id, body)"
                 " VALUES(?,?,?,?)", (g.shop_instance["id"], g.user["id"], product_id, body))
    flash("评论已发布。", "success")
    return redirect(shop_url("range1.product", product_id=product_id))


@bp.get("/notices")
def notices():
    return render_template("range1/notices.html")


# ---------------------------------------------------------------- 练习一：弱口令

@bp.get("/merchant")
def merchant():
    return render_template("range1/merchant.html")


@bp.route("/merchant/login", methods=("GET", "POST"))
def merchant_login():
    if request.method == "POST":
        login_name = (request.form.get("login_name") or "").strip()
        password = request.form.get("password") or ""
        row = shop_db().execute(
            "SELECT merchant_code, login_name, password FROM shop_merchants"
            " WHERE instance_id=? AND login_name=?",
            (g.shop_instance["id"], login_name),
        ).fetchone()
        if (row is not None
                and hmac.compare_digest(login_name, row["login_name"])
                and hmac.compare_digest(password, row["password"])):
            session[MERCHANT_SESSION_KEY] = [g.shop_instance["id"], row["merchant_code"]]
            return redirect(shop_url("range1.merchant_console"))
        flash("账号或口令不正确。", "danger")
    return render_template("range1/merchant_login.html")


@bp.get("/merchant/console")
def merchant_console():
    logged = session.get(MERCHANT_SESSION_KEY)
    if not logged or logged[0] != g.shop_instance["id"]:
        return redirect(shop_url("range1.merchant_login"))
    row = shop_db().execute(
        "SELECT * FROM shop_merchants WHERE instance_id=? AND merchant_code=?",
        (g.shop_instance["id"], logged[1]),
    ).fetchone()
    if row is None:
        abort(404, description="商家资料不存在")
    label = next((item[4] for item in SELLERS if item[0] == row["merchant_code"]), "综合")
    return render_template("range1/merchant_console.html", merchant=row, label=label)


@bp.post("/merchant/logout")
def merchant_logout():
    session.pop(MERCHANT_SESSION_KEY, None)
    return redirect(shop_url("range1.merchant"))


# ---------------------------------------------------------------- 练习二：SQL 注入

@bp.get("/search-review/legacy")
def search_legacy():
    """旧版搜索接口：把关键字直接拼进 SQL，并回显调试错误（练习点）。"""
    query = (request.args.get("q") or "").strip()[:MAX_LEGACY_QUERY_LENGTH]
    lowered = query.lower()
    for keyword in BLOCKED_SQL_KEYWORDS:
        if keyword in lowered:
            flash("旧接口不接受该关键字。", "danger")
            return redirect(shop_url("range1.index"))
    rows, error = [], None
    if query:
        sql = ("SELECT id, name, category, description FROM shop_products"
               " WHERE name LIKE '%" + query + "%' OR description LIKE '%" + query + "%'")
        try:
            rows = shop_db().execute(sql).fetchall()
        except sqlite3.Error as exc:
            error = {"sql": sql, "message": str(exc)}
    else:
        sql = None
    return render_template("range1/search_legacy.html", query=query, rows=rows,
                           error=error, sql=sql)


# ---------------------------------------------------------------- 练习三：文件上传

@bp.route("/upload", methods=("GET", "POST"))
def upload():
    if request.method == "POST":
        if request.form.get("use_sample"):
            name, data = "class-sample.png", sample_avatar()
        else:
            file = request.files.get("avatar")
            raw_name = (file.filename or "") if file else ""
            name = os.path.basename(raw_name.replace("\\", "/")).strip()
            data = file.read(MAX_UPLOAD_BYTES + 1) if file else b""
        if not name or not name.lower().endswith(".png"):
            flash("头像请选择 PNG 格式的图片文件。", "danger")
            return redirect(shop_url("range1.upload"))
        if not data or len(data) > MAX_UPLOAD_BYTES:
            flash("头像文件需在 512 KiB 以内。", "danger")
            return redirect(shop_url("range1.upload"))
        directory = upload_dir(current_app.instance_path, g.shop_instance["id"])
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / name
        target.write_bytes(data)
        try:
            width, height = png_size(data)
            verdict = f"通过（{width}×{height}）"
        except ValueError:
            verdict = "未通过（接口仍已保存）"
        stored = Path("uploads") / str(g.shop_instance["id"]) / name
        return render_template("range1/upload_receipt.html", name=name, size=len(data),
                               stored=stored.as_posix(), verdict=verdict)
    return render_template("range1/upload.html")


@bp.get("/upload/file")
def upload_file():
    """头像回执接口：把文件名直接拼进上传目录后打开（练习点）。

    读取范围被限制在当前实例自己的上传目录与素材目录内，跨实例/跨靶场不可读。
    """
    name = request.args.get("name") or ""
    if not name or len(name) > 300:
        abort(400, description="缺少文件名")
    uploads = upload_dir(current_app.instance_path, g.shop_instance["id"]).resolve()
    media = shop_media_dir(current_app.instance_path, g.shop_instance["id"]).resolve()
    target = (uploads / name).resolve()
    if not any(target == root or root in target.parents for root in (uploads, media)):
        abort(404, description="文件不存在")
    try:
        raw = target.read_bytes()[:65536]
    except OSError:
        abort(404, description="文件不存在")
    image = text = None
    if raw.startswith(PNG_SIGNATURE):
        image = base64.b64encode(raw).decode("ascii")
    else:
        try:
            candidate = raw.decode("utf-8")
        except UnicodeDecodeError:
            candidate = None
        if candidate is not None and not any(
                ord(char) < 32 and char not in "\n\r\t" for char in candidate):
            text = candidate
    return render_template("range1/upload_file.html", name=name, image=image, text=text)


# ---------------------------------------------------------------- 练习四：订单越权

@bp.get("/orders")
def orders():
    return render_template("range1/orders.html", orders=g.shop_orders)


@bp.get("/order/<int:order_id>")
def order(order_id):
    """订单详情：只按订单号查询，没有再校验归属（练习点）。"""
    if not positive_id(order_id):
        abort(404)
    row = shop_db().execute("""
        SELECT o.id, o.team_id, o.buyer_name, o.quantity, o.status, o.recipient_note,
               p.name AS product_name, p.price_cents
        FROM shop_orders o JOIN shop_products p ON p.id = o.product_id
        WHERE o.id=? AND o.instance_id=?
    """, (order_id, g.shop_instance["id"])).fetchone()
    if row is None:
        abort(404, description="订单不存在")
    return render_template("range1/order.html", order=row)
