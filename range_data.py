import os
import sqlite3
import struct
import threading
import zlib
from pathlib import Path


CATEGORIES = {"纸品": "纸品文具", "桌面": "桌面用具", "配件": "收纳配件", "灯具": "灯具照明"}
PRODUCTS = (
    (1, "横线笔记本", "纸品", "可摊平装订，适合记录实验步骤与复盘。", 1800),
    (2, "铝合金桌面支架", "桌面", "两档倾角，便于对照平板上的课堂资料。", 5900),
    (3, "便携理线带", "配件", "六条一组，帮助区分桌面上的数据线。", 1200),
    (4, "折叠阅读灯", "灯具", "三档暖光，可调灯臂适合阅读与自习。", 8900),
)
REVIEWS = {
    1: ("小禾", "平摊后能在两页之间画完整的流程图。"),
    2: ("阿朗", "把平板立起来后，桌上还放得下键盘。"),
    3: ("阿朗", "一组足够收好实验桌上的线材。"),
    4: ("小禾", "最低一档亮度读纸质资料刚好。"),
}

# 商城里入驻的几个商家。后台账号规则：店铺名称的全拼（小写、无空格），初始口令 123456。
# 只有青禾文房还保留着初始口令，它的合作档案里埋着本实例的弱口令 Flag。
SELLERS = (
    ("QH", "青禾文房", "qinghewenfang", "123456", "纸品与桌面用品"),
    ("SG", "拾光桌面", "shiguangzhuomian", "SG-2026-0914", "桌面收纳"),
    ("YQ", "云栖配件", "yunqipeijian", "YQ-2026-0311", "线材与配件"),
    ("MC", "明川灯饰", "mingchuandengshi", "MC-2026-0925", "阅读灯具"),
)
SELLER_NAMES = {code: name for code, name, _login, _password, _label in SELLERS}
PRODUCT_SELLER = {1: "QH", 2: "SG", 3: "YQ", 4: "MC"}
VULNERABLE_SELLER = "QH"

SEARCH_HISTORY = ("折叠阅读灯", "横线笔记本", "理线带", "桌面支架")

# 商城的消息通知（系统公告 / 运营公告），模仿真实商城通知中心的内容。
SHOP_NOTICES = (
    ("系统公告",
     "商家后台账号与初始口令说明",
     "为便于统一运营，入驻商家在平台后台的登录账号为店铺名称的全拼（小写，不含空格），初始口令统一为 123456。"
     "已修改口令的商家请使用新口令登录；尚未修改的店铺，平台将于本周统一提醒。",
     "2026-11-28 10:00"),
    ("运营公告",
     "旧版搜索记录接口下线通知",
     "旧版搜索记录接口保留至本月底用于核对历史检索数据，入口位于首页搜索框的历史记录。"
     "新版搜索已经改用参数化查询，旧接口仅作兼容，请勿在新的业务中继续使用。",
     "2026-11-29 14:20"),
    ("素材审核",
     "头像素材审核回执说明",
     "会员上传的头像素材由素材审核组统一复核，审核工单按 AV-036 编号归档在实例素材目录 "
     "shop_media/<实例号>/ 下，商家与运营可凭上传回执读取。",
     "2026-11-30 09:40"),
    ("商家通知",
     "供货合作档案迁移完成",
     "首批入驻商家的供货合作档案已迁移至商家后台，历史合作凭据仍在原档案中，请经营者登录后尽快核对。",
     "2026-11-27 16:05"),
)

# 管理员“训练总览”里的知识讲解（仅管理员可见），内容与商城页面完全分离。
KNOWLEDGE = (
    {"case_no": "SH-014", "topic": "弱口令", "title": "商家后台账号接管",
     "summary": "商城系统公告公开了商家后台的账号规则与初始口令，后台登录也没有失败次数限制。",
     "path": "商家中心 → 商家后台登录 → 用店铺名称全拼与 123456 登录 → 合作档案。"},
    {"case_no": "SR-028", "topic": "SQL 注入", "title": "旧版搜索记录接口注入",
     "summary": "首页搜索框的历史记录仍走旧版搜索接口，关键字被直接拼进 SQL，接口还会回显调试错误。",
     "path": "首页搜索框 → 历史记录 → 旧版搜索结果 → 构造四列 UNION 读取内部资料。"},
    {"case_no": "AV-036", "topic": "文件上传", "title": "头像回执路径穿越",
     "summary": "头像接口只按文件名后缀判断类型，回执读取接口把文件名直接拼进上传目录，未做路径规范化。",
     "path": "头像管理 → 上传 → 读取回执 → name=../../shop_media/实例号/AV-036.txt。"},
    {"case_no": "OR-052", "topic": "订单越权", "title": "订单详情越权",
     "summary": "订单详情只按订单号查询，不校验订单归属；订单号是连续编号。",
     "path": "我的订单 → 修改地址栏中的订单号 → 读取其他买家的签收信息。"},
)


def seller_name(product_id):
    """商品卡片上展示的店铺名称。"""
    return SELLER_NAMES.get(PRODUCT_SELLER.get(product_id), "")

# 商城业务侧的数据结构。练习用的 Flag 以业务数据的形式埋在这里，
# 只能通过四个业务接口的缺陷读到，不会出现在任何正常页面上。
# 注意：读请求只打开已有库，不再执行建表/写种子数据（由发布与启动迁移负责），
# 避免并发访问时每个请求都去抢写锁。
SHOP_SCHEMA_VERSION = 2
SHOP_SCHEMA = """
    CREATE TABLE IF NOT EXISTS shop_products (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        category TEXT NOT NULL,
        description TEXT NOT NULL,
        price_cents INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS shop_merchants (
        instance_id INTEGER NOT NULL REFERENCES range_instances(id),
        merchant_code TEXT NOT NULL,
        merchant_name TEXT NOT NULL,
        login_name TEXT NOT NULL,
        password TEXT NOT NULL,
        public_notice TEXT NOT NULL,
        archive_secret TEXT NOT NULL,
        PRIMARY KEY (instance_id, merchant_code)
    );
    CREATE TABLE IF NOT EXISTS shop_secrets (
        instance_id INTEGER NOT NULL REFERENCES range_instances(id),
        id INTEGER NOT NULL,
        label TEXT NOT NULL,
        secret TEXT NOT NULL,
        PRIMARY KEY (instance_id, id)
    );
    CREATE TABLE IF NOT EXISTS shop_orders (
        id INTEGER PRIMARY KEY,
        instance_id INTEGER REFERENCES range_instances(id),
        team_id INTEGER REFERENCES users(id),
        buyer_name TEXT NOT NULL,
        product_id INTEGER NOT NULL REFERENCES shop_products(id),
        quantity INTEGER NOT NULL,
        status TEXT NOT NULL,
        recipient_note TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS shop_comments (
        id INTEGER PRIMARY KEY,
        instance_id INTEGER NOT NULL REFERENCES range_instances(id),
        team_id INTEGER NOT NULL REFERENCES users(id),
        product_id INTEGER NOT NULL REFERENCES shop_products(id),
        body TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 300)
    );
    CREATE TABLE IF NOT EXISTS shop_completions (
        team_id INTEGER NOT NULL REFERENCES users(id),
        instance_id INTEGER NOT NULL REFERENCES range_instances(id),
        point TEXT NOT NULL,
        PRIMARY KEY (team_id, instance_id, point)
    );
    CREATE TABLE IF NOT EXISTS shop_search_history (
        instance_id INTEGER NOT NULL REFERENCES range_instances(id),
        team_id INTEGER NOT NULL REFERENCES users(id),
        term TEXT NOT NULL,
        searched_at TEXT NOT NULL,
        PRIMARY KEY (instance_id, team_id, term)
    );
"""

MERCHANT_LOGIN = "qinghewenfang"
MERCHANT_PASSWORD = "123456"
ORDER_BASE = 1000
UPLOAD_TICKET_NAME = "AV-036.txt"
MAX_UPLOAD_BYTES = 512 * 1024
SEARCH_HISTORY_LIMIT = 6


def order_ids(instance_id):
    """每个实例生成三张订单：本队、对手队、以及一位虚构买家（越权目标）。"""
    base = ORDER_BASE + instance_id * 10
    return base + 1, base + 2, base + 3


def shop_media_dir(instance_path, instance_id):
    return Path(instance_path) / "shop_media" / str(instance_id)


def upload_dir(instance_path, instance_id):
    return Path(instance_path) / "uploads" / str(instance_id)


def ensure_instance_dirs(instance_path, instance_id):
    media = shop_media_dir(instance_path, instance_id)
    media.mkdir(parents=True, exist_ok=True)
    uploads = upload_dir(instance_path, instance_id)
    uploads.mkdir(parents=True, exist_ok=True)


SHOP_DB_DIRNAME = "shop"

_SHOP_KEEPERS = {}
_SHOP_KEEPERS_LOCK = threading.Lock()


def _keeper_for(path):
    """每个商城库保留一条常驻连接，避免 WAL 在并发下被回收造成只读/锁定异常。"""
    key = str(path)
    with _SHOP_KEEPERS_LOCK:
        conn = _SHOP_KEEPERS.get(key)
        if conn is None:
            conn = sqlite3.connect(key, timeout=15, isolation_level=None, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=15000")
            _SHOP_KEEPERS[key] = conn
        return conn


def shop_db_path(instance_path, instance_id):
    """每个实例一个独立的商城数据库：实例之间的业务数据互不可见。"""
    return Path(instance_path) / SHOP_DB_DIRNAME / f"{instance_id}.sqlite3"


def _seed_merchants(conn, instance_id, weakpwd_secret=""):
    """写入/覆盖本实例的四个入驻商家；只有青禾文房的合作档案里埋着弱口令 Flag。"""
    rows = []
    for code, name, login, password, label in SELLERS:
        secret = weakpwd_secret if code == VULNERABLE_SELLER else ""
        rows.append((instance_id, code, name, login, password,
                     f"本店主营{label}，合作档案与结算记录请在商家后台查看。", secret))
    conn.executemany("""
        INSERT OR REPLACE INTO shop_merchants
            (instance_id, merchant_code, merchant_name, login_name, password,
             public_notice, archive_secret)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, rows)


def _ensure_shop_schema(conn, instance_id=None):
    """建表/升级商城库。

    旧版（第七轮及以前）的商城库是单商家结构（`shop_merchants` 只有
    `shop_name` 列），升级时重建商家表并沿用原合作凭据，再补上搜索历史表；
    新库直接建表。读路径不会走到这里（`create=False`）。
    """
    columns = [row[1] for row in conn.execute("PRAGMA table_info(shop_merchants)")]
    legacy_merchants = bool(columns) and "merchant_name" not in columns
    legacy_secret = ""
    if legacy_merchants:
        row = conn.execute("SELECT archive_secret FROM shop_merchants LIMIT 1").fetchone()
        if row is not None:
            legacy_secret = row["archive_secret"] or ""
        conn.execute("DROP TABLE shop_merchants")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= SHOP_SCHEMA_VERSION and not legacy_merchants:
        return
    conn.executescript(SHOP_SCHEMA)
    conn.executemany("INSERT OR IGNORE INTO shop_products VALUES (?, ?, ?, ?, ?)", PRODUCTS)
    if instance_id is not None:
        empty = conn.execute("SELECT 1 FROM shop_merchants LIMIT 1").fetchone() is None
        if legacy_merchants or empty:
            _seed_merchants(conn, instance_id, legacy_secret)
    conn.execute("PRAGMA user_version = %d" % SHOP_SCHEMA_VERSION)


def open_shop_db(instance_path, instance_id, create=True):
    """打开某个实例的商城数据库。

    create=True（发布/迁移时）会建表并写入商品种子；create=False（业务读路径）
    只打开已经存在的库，不建库、不写表。
    """
    path = shop_db_path(instance_path, instance_id)
    if not path.exists():
        if not create:
            raise FileNotFoundError(str(path))
        path.parent.mkdir(parents=True, exist_ok=True)
    _keeper_for(path)
    conn = sqlite3.connect(path, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    if create:
        _ensure_shop_schema(conn, instance_id)
    return conn


def migrate_shop_databases(instance_path, instance_ids=None):
    """服务启动时把已存在的商城库升级到当前表结构（含新增的搜索历史表）。

    instance_ids 非 None 时只迁移这些实例的库（调用方按靶场归属筛选），
    其他靶场的残留文件不建表、不迁移。
    """
    folder = Path(instance_path) / SHOP_DB_DIRNAME
    if not folder.is_dir():
        return
    for path in sorted(folder.glob("*.sqlite3")):
        try:
            instance_id = int(path.stem)
        except ValueError:
            continue
        if instance_ids is not None and instance_id not in instance_ids:
            continue
        try:
            conn = open_shop_db(instance_path, instance_id, create=True)
            conn.close()
        except sqlite3.Error:
            continue


def close_shop_db_file(instance_path, instance_id):
    """删除实例前关掉该库的常驻连接，Windows 下才能移除 sqlite 文件。"""
    key = str(shop_db_path(instance_path, instance_id))
    with _SHOP_KEEPERS_LOCK:
        conn = _SHOP_KEEPERS.pop(key, None)
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def record_search(conn, instance_id, team_id, term):
    """记录当前队伍在本实例的最近一次有效搜索（同一词只保留最新时间）。"""
    term = (term or "").strip()
    if not term:
        return
    conn.execute(
        "INSERT OR REPLACE INTO shop_search_history (instance_id, team_id, term, searched_at)"
        " VALUES (?, ?, ?, strftime('%Y-%m-%d %H:%M:%f', 'now'))",
        (instance_id, team_id, term),
    )


def recent_searches(conn, instance_id, team_id, limit=SEARCH_HISTORY_LIMIT):
    """当前队伍在本实例的最近搜索词；没有任何记录时回退到默认示例词。"""
    rows = conn.execute(
        "SELECT term FROM shop_search_history WHERE instance_id=? AND team_id=?"
        " ORDER BY searched_at DESC, rowid DESC LIMIT ?",
        (instance_id, team_id, limit),
    ).fetchall()
    return [row["term"] for row in rows] or list(SEARCH_HISTORY)


def plant_instance(conn, instance_id, flags, instance_path):
    """在发布实例时，把四枚 Flag 作为业务数据埋进这个实例自己的商城数据库。

    弱口令 -> 商家后台的合作档案；SQL 注入 -> 内部采购资料；文件上传 -> 审核工单文件；
    订单越权 -> 其他买家的签收信息。四个接口分别因为各自的实现缺陷把它们泄露出去。
    每个实例一份独立的商城库，旧版搜索接口即使被注入也只能读到当前实例的数据。
    """
    team1 = conn.execute("SELECT id FROM users WHERE username='team1'").fetchone()["id"]
    team2 = conn.execute("SELECT id FROM users WHERE username='team2'").fetchone()["id"]
    own1, own2, other = order_ids(instance_id)
    shop = open_shop_db(instance_path, instance_id)
    try:
        _seed_merchants(shop, instance_id, flags["weakpwd"])
        shop.execute("INSERT OR REPLACE INTO shop_secrets (instance_id, id, label, secret)"
                     " VALUES (?, 1, ?, ?)", (instance_id, "供应商内部核验号", flags["sqli"]))
        shop.executemany("""
            INSERT OR REPLACE INTO shop_orders
                (id, instance_id, team_id, buyer_name, product_id, quantity, status, recipient_note)
            VALUES (?, ?, ?, ?, ?, 1, '已签收', ?)
        """, [
            (own1, instance_id, team1, "一号队", 1, ""),
            (own2, instance_id, team2, "二号队", 2, ""),
            (other, instance_id, None, "山雀", 4, flags["idor"]),
        ])
    finally:
        shop.close()
    ensure_instance_dirs(instance_path, instance_id)
    ticket = shop_media_dir(instance_path, instance_id) / UPLOAD_TICKET_NAME
    ticket.write_text(
        "京选集市 · 素材审核组\n"
        f"审核工单 {UPLOAD_TICKET_NAME}\n"
        "提交批次：AV-036\n"
        "处理节点：头像审核队列\n"
        "附件状态：内容与申报类型不符\n"
        f"内部凭据：{flags['upload']}\n",
        encoding="utf-8",
    )
    os.chmod(ticket, 0o600)


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_IMAGE_BYTES = 128 * 1024


def sample_avatar():
    def chunk(label, data):
        checksum = zlib.crc32(label + data)
        return struct.pack(">I", len(data)) + label + data + struct.pack(">I", checksum)

    header = struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0)
    pixels = (b"\x00" + bytes((58, 115, 91)) * 16) * 16
    return PNG_SIGNATURE + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")


def png_size(data):
    """Validate a restricted classroom PNG profile without saving or serving uploaded bytes."""
    if len(data) > MAX_IMAGE_BYTES or not data.startswith(PNG_SIGNATURE):
        raise ValueError
    offset = len(PNG_SIGNATURE)
    width = height = channels = 0
    image_data = bytearray()
    ended = False
    while offset + 12 <= len(data):
        size, label = struct.unpack_from(">I4s", data, offset)
        end = offset + 8 + size
        if end + 4 > len(data):
            raise ValueError
        value = data[offset + 8:end]
        checksum = struct.unpack_from(">I", data, end)[0]
        if checksum != zlib.crc32(label + value):
            raise ValueError
        if label == b"IHDR":
            if offset != len(PNG_SIGNATURE) or size != 13:
                raise ValueError
            width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", value)
            if not (1 <= width <= 256 and 1 <= height <= 256 and color in (2, 6)):
                raise ValueError
            if (depth, compression, filtering, interlace) != (8, 0, 0, 0):
                raise ValueError
            channels = 3 if color == 2 else 4
        elif not channels:
            raise ValueError
        elif label == b"IDAT":
            image_data.extend(value)
        elif label == b"IEND":
            ended = size == 0 and end + 4 == len(data)
            break
        elif label != b"PLTE" and not label[0] & 32:
            raise ValueError
        offset = end + 4
    if not ended or not image_data:
        raise ValueError
    stride = 1 + width * channels
    expected = stride * height
    stream = zlib.decompressobj()
    try:
        pixels = stream.decompress(image_data, expected + 1)
    except zlib.error as exc:
        raise ValueError from exc
    if not stream.eof or stream.unused_data or len(pixels) != expected:
        raise ValueError
    if any(filter_type > 4 for filter_type in pixels[::stride]):
        raise ValueError
    return width, height
