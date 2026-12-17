import hashlib
import json
import os
import queue
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import current_app, g
from werkzeug.security import generate_password_hash

from judge import decide


# 每个靶场恰好四枚 Flag、满分 40；判分、榜单、结算、扣分逻辑与靶场无关。
RANGE_POINTS = {
    "range1_jd_shop": ("weakpwd", "sqli", "upload", "idor"),
    "range2_clinic": ("appointment_tamper", "report_idor",
                      "ai_key_leak", "report_file_leak"),
}
# 兼容旧测试与旧代码：默认靶场一的旗点。
POINTS = RANGE_POINTS["range1_jd_shop"]
ALL_POINTS = tuple(sorted({point for points in RANGE_POINTS.values() for point in points}))
# 靶场代码 → 靶场首页端点：实例列表里的“进入实例”按这个映射跳转。
RANGE_HOME_ENDPOINTS = {"range1_jd_shop": "range1.index",
                        "range2_clinic": "clinic.index"}
DEFAULT_DURATION_MINUTES = 15
MIN_DURATION_MINUTES = 1
MAX_DURATION_MINUTES = 10080  # 7 天
TIMESTAMP = "%Y-%m-%d %H:%M:%S.%f"


def utc_now_text():
    return datetime.now(timezone.utc).strftime(TIMESTAMP)[:23]


def deadline_text(duration_minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=duration_minutes)).strftime(TIMESTAMP)[:23]


def parse_duration(raw):
    """返回 1..10080 之间的整数分钟数；无效输入返回 None。"""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if MIN_DURATION_MINUTES <= value <= MAX_DURATION_MINUTES else None


def hk_time(value):
    if not value:
        return "—"
    parsed = None
    for fmt in (TIMESTAMP, "%Y-%m-%d %H:%M:%S"):
        try:
            parsed = datetime.strptime(value[:23], fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        return "—"
    parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")


def deadline_epoch_ms(value):
    """把库里的截止时间转成毫秒时间戳，供页面倒计时使用；未设置时限返回 None。"""
    if not value:
        return None
    parsed = datetime.strptime(value[:23], TIMESTAMP).replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'team')),
    team_name TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS ranges (
    id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, title TEXT NOT NULL,
    description TEXT NOT NULL, vuln_types TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('available', 'disabled'))
);
CREATE TABLE IF NOT EXISTS range_instances (
    id INTEGER PRIMARY KEY, range_id INTEGER NOT NULL REFERENCES ranges(id),
    published_by INTEGER NOT NULL REFERENCES users(id),
    published_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f','now')),
    status TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running','closed')),
    deadline TEXT,
    archived_at TEXT,
    runtime_key TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS instance_settlements (
    id INTEGER PRIMARY KEY, instance_id INTEGER NOT NULL UNIQUE REFERENCES range_instances(id),
    settled_at TEXT NOT NULL, team_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS settlement_rows (
    settlement_id INTEGER NOT NULL REFERENCES instance_settlements(id),
    rank INTEGER NOT NULL, team_id INTEGER NOT NULL REFERENCES users(id),
    team_name TEXT NOT NULL, score INTEGER NOT NULL, solved INTEGER NOT NULL,
    PRIMARY KEY (settlement_id, rank)
);
CREATE TABLE IF NOT EXISTS flags (
    id INTEGER PRIMARY KEY, instance_id INTEGER NOT NULL REFERENCES range_instances(id),
    vuln_point TEXT NOT NULL CHECK (vuln_point IN ('weakpwd','sqli','upload','idor',
        'appointment_tamper','report_idor','ai_key_leak','report_file_leak')),
    flag_hash TEXT NOT NULL UNIQUE, score INTEGER NOT NULL DEFAULT 10 CHECK (score = 10),
    UNIQUE (instance_id, vuln_point), UNIQUE (id, instance_id)
);
CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY, team_id INTEGER NOT NULL REFERENCES users(id),
    instance_id INTEGER NOT NULL REFERENCES range_instances(id), flag_id INTEGER,
    submitted_hash TEXT NOT NULL, correct INTEGER NOT NULL CHECK (correct IN (0,1)),
    scored INTEGER NOT NULL CHECK (scored IN (0,1) AND scored <= correct),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f','now')),
    CHECK ((flag_id IS NULL AND correct = 0) OR (flag_id IS NOT NULL AND correct = 1)),
    FOREIGN KEY (flag_id, instance_id) REFERENCES flags(id, instance_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_score_once ON submissions(team_id, flag_id)
    WHERE scored = 1;
CREATE INDEX IF NOT EXISTS idx_team_attempts ON submissions(team_id, instance_id, id);
CREATE TABLE IF NOT EXISTS penalties (
    id INTEGER PRIMARY KEY, team_id INTEGER NOT NULL REFERENCES users(id),
    instance_id INTEGER NOT NULL REFERENCES range_instances(id),
    amount INTEGER NOT NULL DEFAULT -50 CHECK (amount = -50), reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(team_id, instance_id)
);
CREATE TABLE IF NOT EXISTS platform_config (
    name TEXT PRIMARY KEY, value TEXT NOT NULL
);
"""

# 总榜只统计当前仍在使用的实例：服务重启时旧实例会被归档（清空对战现场），
# 归档实例保留给管理员查看和删除，但不再计入队伍总分与已解数。
SCORES_VIEW = """
CREATE VIEW v_scores AS
WITH live AS (
    SELECT id FROM range_instances WHERE archived_at IS NULL
), awarded AS (
    SELECT s.team_id, SUM(f.score) AS earned, COUNT(*) AS solved,
           MIN(s.created_at) AS first_solve
    FROM submissions s JOIN flags f ON f.id = s.flag_id
    WHERE s.scored = 1 AND s.instance_id IN (SELECT id FROM live)
    GROUP BY s.team_id
), deductions AS (
    SELECT team_id, SUM(amount) AS total FROM penalties
    WHERE instance_id IN (SELECT id FROM live)
    GROUP BY team_id
)
SELECT u.id AS team_id, u.team_name,
       COALESCE(a.earned, 0) + COALESCE(d.total, 0) AS score,
       COALESCE(a.solved, 0) AS solved, a.first_solve,
       (SELECT MIN(s.id) FROM submissions s WHERE s.team_id = u.id AND s.scored = 1
        AND s.instance_id IN (SELECT id FROM live) AND s.created_at = a.first_solve)
        AS first_submission_id
FROM users u
LEFT JOIN awarded a ON a.team_id = u.id
LEFT JOIN deductions d ON d.team_id = u.id
WHERE u.role = 'team'
ORDER BY score DESC, a.first_solve IS NULL, first_solve, first_submission_id, team_id;
"""

USERS = (
    ("admin", "admin123", "admin", None),
    ("team1", "team123", "team", "一号队"),
    ("team2", "team123", "team", "二号队"),
)
RANGES = (
    ("range1_jd_shop", "类京东购物平台",
     "进入京选集市，通过四个业务接口中真实存在的缺陷拿到四枚 Flag（数据泄露类）。",
     "弱口令、SQL 注入、文件上传、越权访问", "available"),
    ("range2_clinic", "校医院预约平台",
     "进入校园预约系统，通过三处越权与一处前端密钥泄露拿到四枚 Flag（数据泄露类）。",
     "越权访问、前端密钥泄露、报告附件越权浏览", "available"),
    ("range3_placeholder", "靶场三号", "预留靶场", "", "disabled"),
)


# 连接管理：进程级常驻 keeper + 线程级长连接 + 进程级可重入写锁。
# 根因：请求级连接随 teardown 关闭后，WAL 模式会在连接归零时回收 -wal/-shm，
# 并发新建连接与该回收竞态，偶发把新连接降级为只读（BEGIN IMMEDIATE 报
# "attempt to write a readonly database"），且只读连接上重试无法自愈。
_KEEPERS = {}
_KEEPERS_LOCK = threading.Lock()
_WRITE_LOCK = threading.RLock()
_local = threading.local()


def _keeper_for(path):
    """进程级常驻连接：保证连接数永不归零，WAL 文件不被回收。"""
    path = str(path)
    with _KEEPERS_LOCK:
        conn = _KEEPERS.get(path)
        if conn is None:
            conn = sqlite3.connect(path, timeout=15, isolation_level=None,
                                   check_same_thread=False)
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA journal_mode=WAL")
            _KEEPERS[path] = conn
        return conn


def _thread_conns():
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = _local.conns = {}
    return conns


def get_db():
    path = str(Path(current_app.instance_path) / "platform.sqlite3")
    _keeper_for(path)  # 先确保常驻连接存在，避免 WAL 文件被回收
    conns = _thread_conns()
    conn = conns.get(path)
    if conn is None:
        conn = sqlite3.connect(path, timeout=15, isolation_level=None,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conns[path] = conn
    g.db = conn
    return conn


def close_db(_error=None):
    # 连接按线程复用不关闭，只解除请求上下文引用。
    g.pop("db", None)


@contextmanager
def write_transaction(conn):
    with _WRITE_LOCK:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def _migrate_flags_points(conn):
    """旧库的 flags 表只允许靶场一的四个旗点：重建为支持全部靶场。"""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='flags'").fetchone()
    if row is None or "report_file_leak" in (row["sql"] or ""):
        return
    allowed = ", ".join("'%s'" % point for point in ALL_POINTS)
    # 视图 v_scores 引用了 flags：重建表之前必须先删视图，否则 RENAME 会因视图解析失败而报
    # "error in view v_scores: no such table: main.flags"。init_db 会在迁移之后重建视图。
    conn.execute("DROP VIEW IF EXISTS v_scores")
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE TABLE flags_new (
                id INTEGER PRIMARY KEY, instance_id INTEGER NOT NULL REFERENCES range_instances(id),
                vuln_point TEXT NOT NULL CHECK (vuln_point IN (%s)),
                flag_hash TEXT NOT NULL UNIQUE, score INTEGER NOT NULL DEFAULT 10 CHECK (score = 10),
                UNIQUE (instance_id, vuln_point), UNIQUE (id, instance_id)
            )""" % allowed)
        conn.execute("INSERT OR IGNORE INTO flags_new(id,instance_id,vuln_point,flag_hash,score)"
                     " SELECT id,instance_id,"
                     " CASE WHEN vuln_point='ai_billing_leak' THEN 'report_file_leak'"
                     " ELSE vuln_point END, flag_hash, score FROM flags")
        conn.execute("DROP TABLE flags")
        conn.execute("ALTER TABLE flags_new RENAME TO flags")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _normalize_ranges(conn):
    """让每个靶场按 RANGES 的顺序占用 1、2、3 号预留位。

    校医院靶场上线时，旧库里的 2、3 号还是“预留”占位，新靶场被追加到了 4 号。
    这里按代码把靶场搬回编号对应的预留位，并同步挪动引用它的实例，避免管理员
    在发布管理里看到“靶场二号（预留）”与“校医院预约平台 #4”并存的错位。
    """
    desired = [row[0] for row in RANGES]
    rows = conn.execute("SELECT id, code FROM ranges ORDER BY id").fetchall()
    existing = {row["code"]: row["id"] for row in rows}
    if [existing.get(code) for code in desired] == list(range(1, len(desired) + 1)):
        return
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        # 先把现有行整体挪到负数临时编号，腾出 1..N 的主键位，避免主键冲突。
        for row in rows:
            conn.execute("UPDATE range_instances SET range_id=? WHERE range_id=?",
                         (-1000 - row["id"], row["id"]))
            conn.execute("UPDATE ranges SET id=? WHERE id=?", (-1000 - row["id"], row["id"]))
        keep = set(desired)
        for index, (code, title, description, vuln_types, status) in enumerate(RANGES, start=1):
            old_id = existing.get(code)
            if old_id is not None:
                conn.execute("UPDATE range_instances SET range_id=? WHERE range_id=?",
                             (index, -1000 - old_id))
                conn.execute("DELETE FROM ranges WHERE id=?", (-1000 - old_id,))
            conn.execute(
                "INSERT INTO ranges(id, code, title, description, vuln_types, status)"
                " VALUES(?,?,?,?,?,?)",
                (index, code, title, description, vuln_types, status))
        # 旧库里已不在 RANGES 中的占位靶场：没有实例引用就删掉，有引用则保留原编号。
        for row in rows:
            if row["code"] in keep:
                continue
            temp_id = -1000 - row["id"]
            if conn.execute("SELECT 1 FROM range_instances WHERE range_id=? LIMIT 1",
                            (temp_id,)).fetchone() is not None:
                conn.execute("UPDATE ranges SET id=? WHERE id=?", (row["id"], temp_id))
                conn.execute("UPDATE range_instances SET range_id=? WHERE range_id=?",
                             (row["id"], temp_id))
            else:
                conn.execute("DELETE FROM ranges WHERE id=?", (temp_id,))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def init_db():
    runtime = Path(current_app.instance_path) / "runtime"
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = get_db()
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    # 旧版本 range_instances 没有截止时间列：仅当缺少时补列，保留原有数据。
    columns = {row[1] for row in conn.execute("PRAGMA table_info(range_instances)")}
    if "deadline" not in columns:
        conn.execute("ALTER TABLE range_instances ADD COLUMN deadline TEXT")
    if "archived_at" not in columns:
        conn.execute("ALTER TABLE range_instances ADD COLUMN archived_at TEXT")
    _migrate_flags_points(conn)
    # 视图定义随统计口径变化：每次启动重建，避免沿用旧定义。
    conn.execute("DROP VIEW IF EXISTS v_scores")
    conn.executescript(SCORES_VIEW)
    with write_transaction(conn):
        for name, password, role, team_name in USERS:
            if not conn.execute("SELECT 1 FROM users WHERE username=?", (name,)).fetchone():
                conn.execute(
                    "INSERT INTO users(username,password_hash,role,team_name) VALUES(?,?,?,?)",
                    (name, generate_password_hash(password), role, team_name),
                )
        conn.executemany(
            "INSERT OR IGNORE INTO ranges(code,title,description,vuln_types,status) VALUES(?,?,?,?,?)",
            RANGES,
        )
        for code, title, description, vuln_types, status in RANGES:
            conn.execute(
                "UPDATE ranges SET description=?, vuln_types=? WHERE code=?",
                (description, vuln_types, code),
            )
        conn.execute("INSERT OR IGNORE INTO platform_config VALUES('session_key', ?)",
                     (secrets.token_hex(32),))
    # 校医院靶场应占 2 号预留位；旧库把它追加在 4 号，这里统一归位。
    _normalize_ranges(conn)
    # 商城的业务数据自本轮起按实例隔离，存放在 instance/shop/<实例号>.sqlite3；
    # 平台库里不再保留跨实例共享的商城业务表，旧版本遗留的表直接清理。
    for legacy in ("shop_orders", "shop_comments", "shop_completions",
                   "shop_secrets", "shop_merchants", "shop_products"):
        conn.execute(f"DROP TABLE IF EXISTS {legacy}")
    (Path(current_app.instance_path) / "shop").mkdir(parents=True, exist_ok=True)
    # 已有实例的业务库升级到当前结构（商城：搜索历史表；校医院：医生账号表），
    # 只在版本落后时执行一次，不改变业务数据；只迁移属于对应靶场的实例库，
    # 避免旧版本跨靶场访问留下的残留文件被误当成业务库。
    from clinic_data import migrate_clinic_databases
    from range_data import migrate_shop_databases
    migrate_shop_databases(
        current_app.instance_path,
        _instance_ids_for_range(conn, "range1_jd_shop"),
    )
    migrate_clinic_databases(
        current_app.instance_path,
        _instance_ids_for_range(conn, "range2_clinic"),
    )
    # 每次启动清空对战现场：已有实例全部关闭、结算并归档，只留给管理员查看和删除。
    archive_instances_on_startup()
    return conn.execute("SELECT value FROM platform_config WHERE name='session_key'").fetchone()[0]


def _instance_ids_for_range(conn, range_code):
    """属于某个靶场的实例编号集合（业务库迁移时用来判断归属）。"""
    return {
        row["id"]
        for row in conn.execute(
            "SELECT i.id FROM range_instances i JOIN ranges r ON r.id = i.range_id"
            " WHERE r.code = ?",
            (range_code,),
        )
    }


def archive_instances_on_startup():
    """服务重启时归档所有已有实例：进行中的先结算，然后标记 archived_at。

    队伍端从此看不到这些实例，总榜也不再计入它们的得分；管理员仍可在
    发布管理里看到历史实例并逐个或一次性删除。
    """
    conn = get_db()
    rows = conn.execute(
        "SELECT id, status FROM range_instances WHERE archived_at IS NULL ORDER BY id"
    ).fetchall()
    if not rows:
        return 0
    now = utc_now_text()
    with write_transaction(conn):
        for row in rows:
            if row["status"] == "running":
                _settle_locked(conn, row["id"], now)
            conn.execute("UPDATE range_instances SET archived_at=? WHERE id=?", (now, row["id"]))
    return len(rows)


def delete_instance(instance_id):
    """删除一个实例及其全部记录（提交、扣分、结算、业务数据与落盘文件）。"""
    import shutil

    conn = get_db()
    row = conn.execute("SELECT id, runtime_key FROM range_instances WHERE id=?",
                       (instance_id,)).fetchone()
    if row is None:
        return None
    with write_transaction(conn):
        conn.execute("""
            DELETE FROM settlement_rows WHERE settlement_id IN
                (SELECT id FROM instance_settlements WHERE instance_id=?)
        """, (instance_id,))
        conn.execute("DELETE FROM instance_settlements WHERE instance_id=?", (instance_id,))
        conn.execute("DELETE FROM submissions WHERE instance_id=?", (instance_id,))
        conn.execute("DELETE FROM penalties WHERE instance_id=?", (instance_id,))
        conn.execute("DELETE FROM flags WHERE instance_id=?", (instance_id,))
        conn.execute("DELETE FROM range_instances WHERE id=?", (instance_id,))
    base = Path(current_app.instance_path)
    from clinic_data import close_clinic_db_file
    from range_data import close_shop_db_file
    close_shop_db_file(base, instance_id)
    close_clinic_db_file(base, instance_id)
    runtime_file = base / "runtime" / (row["runtime_key"] + ".json")
    try:
        runtime_file.unlink()
    except FileNotFoundError:
        pass
    shop_file = base / "shop" / (str(instance_id) + ".sqlite3")
    for suffix in ("", "-wal", "-shm"):
        try:
            Path(str(shop_file) + suffix).unlink()
        except FileNotFoundError:
            pass
    shutil.rmtree(base / "shop_media" / str(instance_id), ignore_errors=True)
    shutil.rmtree(base / "uploads" / str(instance_id), ignore_errors=True)
    clinic_file = base / "clinic" / (str(instance_id) + ".sqlite3")
    for suffix in ("", "-wal", "-shm"):
        try:
            Path(str(clinic_file) + suffix).unlink()
        except FileNotFoundError:
            pass
    shutil.rmtree(base / "clinic_media" / str(instance_id), ignore_errors=True)
    return row["id"]


def delete_archived_instances():
    """一次删除全部历史（已归档）实例，返回删除数量。"""
    ids = [row["id"] for row in get_db().execute(
        "SELECT id FROM range_instances WHERE archived_at IS NOT NULL ORDER BY id")]
    for instance_id in ids:
        delete_instance(instance_id)
    return len(ids)


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def publish_instance(range_id, admin_id, duration_minutes=DEFAULT_DURATION_MINUTES):
    conn = get_db()
    duration = parse_duration(duration_minutes)
    if duration is None:
        raise ValueError("时长无效")
    published_at = utc_now_text()
    deadline = deadline_text(duration)
    with write_transaction(conn):
        available = conn.execute("SELECT 1 FROM ranges WHERE id=? AND status='available'",
                                 (range_id,)).fetchone()
        if not available:
            return None
        runtime_key = secrets.token_hex(20)
        new_instance = conn.execute(
            "INSERT INTO range_instances(range_id,published_by,published_at,deadline,runtime_key)"
            " VALUES(?,?,?,?,?)",
            (range_id, admin_id, published_at, deadline, runtime_key),
        ).lastrowid
        range_row = conn.execute("SELECT code FROM ranges WHERE id=?", (range_id,)).fetchone()
        range_code = range_row["code"] if range_row else ""
        points = RANGE_POINTS.get(range_code)
        if points is None:
            raise ValueError("未知靶场")
        flags = {point: "flag{" + secrets.token_hex(16) + "}" for point in points}
        conn.executemany("INSERT INTO flags(instance_id,vuln_point,flag_hash) VALUES(?,?,?)",
                         [(new_instance, point, digest(value)) for point, value in flags.items()])
        # 实例在事务提交后才可见。新路径只写一次，不能覆盖其他实例的数据。
        path = Path(current_app.instance_path) / "runtime" / (runtime_key + ".json")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(flags, handle)
            handle.flush()
            os.fsync(handle.fileno())
        # 埋点与实例在同一事务里完成：四枚 Flag 以业务数据的形式落库，
        # 由真实缺陷接口泄露，业务表里没有多余的回放入口。
        if range_code == "range1_jd_shop":
            from range_data import plant_instance
            plant_instance(conn, new_instance, flags, current_app.instance_path)
        elif range_code == "range2_clinic":
            from clinic_data import plant_instance as plant_clinic
            plant_clinic(conn, new_instance, flags, current_app.instance_path)
        else:
            raise ValueError("未知靶场")
    return new_instance


RANK_SQL = """
WITH awarded AS (
    SELECT s.team_id, SUM(f.score) AS earned, COUNT(*) AS solved, MIN(s.created_at) AS first_solve
    FROM submissions s JOIN flags f ON f.id = s.flag_id
    WHERE s.scored = 1 AND s.instance_id = :iid
    GROUP BY s.team_id
), deductions AS (
    SELECT team_id, SUM(amount) AS total FROM penalties WHERE instance_id = :iid GROUP BY team_id
)
SELECT u.id, u.team_name,
       COALESCE(a.earned, 0) + COALESCE(d.total, 0) AS score,
       COALESCE(a.solved, 0) AS solved, a.first_solve,
       (SELECT MIN(s2.id) FROM submissions s2
        WHERE s2.team_id = u.id AND s2.scored = 1 AND s2.instance_id = :iid
          AND s2.created_at = a.first_solve) AS first_submission_id
FROM users u
LEFT JOIN awarded a ON a.team_id = u.id
LEFT JOIN deductions d ON d.team_id = u.id
WHERE u.role = 'team'
ORDER BY score DESC, a.first_solve IS NULL, a.first_solve, first_submission_id, u.id
"""


def _settle_locked(conn, instance_id, settled_at):
    """事务内结算一个实例：关闭并固化本场排名。已结算过则只保证状态关闭。"""
    row = conn.execute("SELECT id, status FROM range_instances WHERE id=?", (instance_id,)).fetchone()
    if row is None:
        return False
    conn.execute("UPDATE range_instances SET status='closed' WHERE id=?", (instance_id,))
    existing = conn.execute("SELECT 1 FROM instance_settlements WHERE instance_id=?",
                            (instance_id,)).fetchone()
    if existing:
        return False
    ranked = conn.execute(RANK_SQL, {"iid": instance_id}).fetchall()
    settlement_id = conn.execute(
        "INSERT INTO instance_settlements(instance_id, settled_at, team_count) VALUES(?,?,?)",
        (instance_id, settled_at, len(ranked)),
    ).lastrowid
    for index, entry in enumerate(ranked, start=1):
        conn.execute(
            "INSERT INTO settlement_rows(settlement_id,rank,team_id,team_name,score,solved)"
            " VALUES(?,?,?,?,?,?)",
            (settlement_id, index, entry["id"], entry["team_name"], entry["score"], entry["solved"]),
        )
    return True


def settle_expired_instances():
    """把已过截止时间的运行实例关闭并结算，只结算一次。

    任何请求都会调用；没有到期实例时只读一次，不做写事务。
    截止时间持久化在服务端，重启后仍按原截止时间继续结算。
    """
    conn = get_db()
    now = utc_now_text()
    if not conn.execute(
        "SELECT 1 FROM range_instances WHERE status='running' AND deadline IS NOT NULL AND deadline <= ?",
        (now,),
    ).fetchone():
        return 0
    settled = 0
    with write_transaction(conn):
        for row in conn.execute(
            "SELECT id FROM range_instances"
            " WHERE status='running' AND deadline IS NOT NULL AND deadline <= ?",
            (now,),
        ).fetchall():
            if _settle_locked(conn, row["id"], now):
                settled += 1
    return settled


def close_instance(instance_id):
    """管理员手动关闭：同样生成结算快照；找不到实例返回 False。"""
    conn = get_db()
    with write_transaction(conn):
        row = conn.execute("SELECT id FROM range_instances WHERE id=?", (instance_id,)).fetchone()
        if row is None:
            return False
        _settle_locked(conn, instance_id, utc_now_text())
    return True


def get_settlement(instance_id):
    conn = get_db()
    header = conn.execute("""
        SELECT s.id, s.instance_id, s.settled_at, s.team_count,
               r.title, i.deadline, i.published_at
        FROM instance_settlements s
        JOIN range_instances i ON i.id = s.instance_id
        JOIN ranges r ON r.id = i.range_id
        WHERE s.instance_id = ?
    """, (instance_id,)).fetchone()
    if header is None:
        return None
    rows = conn.execute(
        "SELECT rank, team_id, team_name, score, solved FROM settlement_rows"
        " WHERE settlement_id = ? ORDER BY rank",
        (header["id"],),
    ).fetchall()
    return header, rows


def read_flag(instance_id, point):
    if point not in ALL_POINTS:
        raise ValueError("未知练习")
    row = get_db().execute("SELECT runtime_key FROM range_instances WHERE id=? AND status='running'",
                           (instance_id,)).fetchone()
    if not row:
        from flask import abort
        abort(409, description="实例未开放")
    path = Path(current_app.instance_path) / "runtime" / (row["runtime_key"] + ".json")
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)[point]


def judge_submission(team_id, instance_id, value):
    conn = get_db()
    hashed = digest(value)
    settle_expired_instances()
    with write_transaction(conn):
        row = conn.execute("SELECT status FROM range_instances WHERE id=?", (instance_id,)).fetchone()
        if row is None:
            return None
        if row["status"] != "running":
            return "CLOSED"
        flag = conn.execute("SELECT id FROM flags WHERE instance_id=? AND flag_hash=?",
                            (instance_id, hashed)).fetchone()
        flag_id = flag["id"] if flag else None
        already_scored = False
        prior_penalty = False
        error_number = 0
        if flag:
            already_scored = conn.execute(
                "SELECT 1 FROM submissions WHERE team_id=? AND flag_id=? AND scored=1",
                (team_id, flag_id),
            ).fetchone() is not None
        else:
            error_number = conn.execute("""
                SELECT 1 + COUNT(*) FROM submissions
                WHERE team_id=? AND instance_id=? AND id > (
                    SELECT COALESCE(MAX(id), 0) FROM submissions
                    WHERE team_id=? AND instance_id=? AND correct=1)
                """, (team_id, instance_id, team_id, instance_id)).fetchone()[0]
            prior_penalty = conn.execute(
                "SELECT 1 FROM penalties WHERE team_id=? AND instance_id=?",
                (team_id, instance_id),
            ).fetchone() is not None
        action = decide(flag is not None, already_scored, error_number, prior_penalty)
        conn.execute("""
            INSERT INTO submissions(team_id,instance_id,flag_id,submitted_hash,correct,scored)
            VALUES(?,?,?,?,?,?)
            """, (team_id, instance_id, flag_id, hashed, flag is not None, action == "SCORE_10"))
        if action == "ERR_PENALTY_50":
            conn.execute("INSERT INTO penalties(team_id,instance_id,reason) VALUES(?,?,?)",
                         (team_id, instance_id, "连续四次错误提交"))
    return action


def list_instances(running_only=False):
    sql = """
        SELECT i.id, i.status, i.published_at, i.deadline, i.archived_at,
               CAST((julianday(i.deadline) - julianday('now')) * 86400 AS INTEGER) AS remaining_seconds,
               st.settled_at, st.id AS settlement_id,
               r.title, r.code, r.description,
               (SELECT COUNT(*) FROM flags f WHERE f.instance_id=i.id) AS flag_count
        FROM range_instances i
        JOIN ranges r ON r.id = i.range_id
        LEFT JOIN instance_settlements st ON st.instance_id = i.id
    """
    if running_only:
        sql += " WHERE i.status='running' AND i.archived_at IS NULL"
    return get_db().execute(sql + " ORDER BY i.id DESC").fetchall()
