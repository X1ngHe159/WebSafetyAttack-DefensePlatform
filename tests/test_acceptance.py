"""Run from the project directory: python -m unittest discover -s tests -v"""

import hashlib
import io
import json
import os
import re
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import ProxyHandler, build_opener

from werkzeug.security import check_password_hash

from app import create_app
from db import RANGE_POINTS, get_db, read_flag
from judge import decide


PROJECT = Path(__file__).resolve().parents[1]
FLAG = re.compile(r"flag\{[0-9a-f]{32}\}")
POINTS = RANGE_POINTS["range1_jd_shop"]
INVALID = "Flag 不存在或不属于进行中实例"
WARNING = "连续错误提交过多，继续错误提交将扣 50 分"
PENALTY = "已扣 50 分，请谨慎提交"


class HiddenToken(HTMLParser):
    def __init__(self):
        super().__init__()
        self.token = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "input" and values.get("name") == "csrf_token":
            self.token = values.get("value")


def one_pixel_png():
    def chunk(kind, data):
        checksum = zlib.crc32(kind + data)
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\x00\x05\x06\x07"))
        + chunk(b"IEND", b"")
    )


class JudgeTests(unittest.TestCase):
    def test_decision_table(self):
        cases = (
            ((True, False, 3, False), "SCORE_10"),
            ((True, True, 3, False), "DUP_NO_SCORE"),
            ((False, False, 1, False), "ERR_NO_PENALTY"),
            ((False, False, 2, False), "ERR_NO_PENALTY"),
            ((False, False, 3, False), "ERR_WARN"),
            ((False, False, 4, False), "ERR_PENALTY_50"),
            ((False, False, 4, True), "ERR_NO_PENALTY"),
            ((False, False, 5, True), "ERR_NO_PENALTY"),
        )
        for inputs, expected in cases:
            with self.subTest(inputs=inputs):
                self.assertEqual(decide(*inputs), expected)


class StartupTests(unittest.TestCase):
    def test_python_app_starts_on_loopback(self):
        runtime = Path(tempfile.mkdtemp(prefix="web-range-boot-"))
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        env = {**os.environ, "PORT": str(port), "WEB_RANGE_INSTANCE_PATH": str(runtime)}
        process = subprocess.Popen(
            [sys.executable, "app.py"],
            cwd=PROJECT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        origin = f"http://127.0.0.1:{port}"
        http = build_opener(ProxyHandler({}))
        try:
            deadline = time.monotonic() + 15
            while True:
                self.assertIsNone(process.poll(), "启动进程意外退出")
                try:
                    with http.open(origin, timeout=2) as response:
                        self.assertEqual(response.status, 200)
                    break
                except URLError:
                    if time.monotonic() >= deadline:
                        self.fail("启动后未能在 15 秒内访问本地首页")
                    time.sleep(0.1)
            with http.open(origin + "/scoreboard", timeout=2) as board:
                self.assertIn("积分榜", board.read().decode())
            conn = sqlite3.connect(runtime / "platform.sqlite3")
            try:
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            finally:
                conn.close()
        finally:
            process.terminate()
            process.wait(timeout=10)


class PlatformTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test_root = Path(tempfile.mkdtemp(prefix="web-range-acceptance-"))

    def setUp(self):
        # Keep all test data under a new OS temporary path, away from the demo.
        self.runtime = self.test_root / self._testMethodName
        self.config = {"TESTING": True, "INSTANCE_PATH": str(self.runtime)}
        self.app = create_app(self.config)

    def rows(self, query, params=()):
        with self.app.app_context():
            return get_db().execute(query, params).fetchall()

    def shop_rows(self, instance_id, query, params=()):
        """读某个实例自己的商城数据库（与平台库隔离）。"""
        from range_data import open_shop_db
        conn = open_shop_db(self.config["INSTANCE_PATH"], instance_id)
        try:
            return conn.execute(query, params).fetchall()
        finally:
            conn.close()

    def scalar(self, query, params=()):
        return self.rows(query, params)[0][0]

    def token(self, client, url):
        response = client.get(url, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        parser = HiddenToken()
        parser.feed(response.get_data(as_text=True))
        self.assertTrue(parser.token, f"缺少表单令牌 {url}")
        return parser.token

    def post(self, client, url, fields, token_url=None):
        data = {"csrf_token": self.token(client, token_url or url), **fields}
        return client.post(url, data=data, follow_redirects=True)

    def login(self, name):
        client = self.app.test_client()
        role = "admin" if name == "admin" else "team"
        password = "admin123" if role == "admin" else "team123"
        page = self.post(client, f"/{role}/login", {"username": name, "password": password})
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.request.path.rstrip("/"), f"/{role}")
        return client

    def publish(self, admin):
        page = self.post(admin, "/admin/publish", {"range_id": 1})
        self.assertEqual(page.status_code, 200)
        return self.scalar("SELECT max(id) FROM range_instances")

    def flags(self, instance_id):
        with self.app.app_context():
            return {point: read_flag(instance_id, point) for point in POINTS}

    def submit(self, client, instance_id, value):
        return self.post(client, "/team/submit", {"instance_id": instance_id, "flag": value})

    def scores(self):
        rows = self.rows("SELECT team_name, score, solved FROM v_scores")
        return {row["team_name"]: (row["score"], row["solved"]) for row in rows}

    def test_authentication_role_checks_and_csrf(self):
        visitor = self.app.test_client()
        self.assertEqual(visitor.get("/scoreboard").status_code, 200)
        for url in ("/team", "/admin", "/range1/", "/clinic/"):
            self.assertIn(visitor.get(url).status_code, (302, 303))
        self.assertEqual(visitor.post("/admin/login", data={"username": "admin", "password": "admin123"}).status_code, 400)
        self.post(visitor, "/admin/login", {"username": "admin", "password": "incorrect"})
        self.assertIn(visitor.get("/admin").status_code, (302, 303))
        admin, team = self.login("admin"), self.login("team1")
        self.assertEqual(team.get("/admin").status_code, 403)
        self.assertEqual(admin.get("/team").status_code, 403)
        self.assertEqual(admin.post("/admin/publish", data={"range_id": 1}).status_code, 400)
        self.assertEqual(team.post("/team/submit", data={"instance_id": 1, "flag": "test"}).status_code, 400)
        self.post(admin, "/admin/publish", {"range_id": 3})
        self.post(admin, "/admin/publish", {"range_id": 99})
        self.assertEqual(self.scalar("SELECT count(*) FROM range_instances"), 0)
        seeds = self.rows("SELECT username, password_hash FROM users")
        self.assertEqual({row["username"] for row in seeds}, {"admin", "team1", "team2"})
        for seed in seeds:
            password = "admin123" if seed["username"] == "admin" else "team123"
            self.assertNotEqual(seed["password_hash"], password)
            self.assertTrue(check_password_hash(seed["password_hash"], password))
        self.assertEqual(self.post(team, "/logout", {}, "/team").status_code, 200)
        self.assertIn(team.get("/team").status_code, (302, 303))

    def test_publish_unique_hashes_persistence_and_wal(self):
        admin = self.login("admin")
        first, second = self.publish(admin), self.publish(admin)
        first_flags, second_flags = self.flags(first), self.flags(second)
        all_flags = set(first_flags.values()) | set(second_flags.values())
        self.assertEqual(len(all_flags), 8)
        self.assertTrue(all(FLAG.fullmatch(value) for value in all_flags))
        expected = {hashlib.sha256(value.encode()).hexdigest() for value in all_flags}
        self.assertEqual({row[0] for row in self.rows("SELECT flag_hash FROM flags")}, expected)
        self.assertEqual(self.scalar("PRAGMA journal_mode"), "wal")
        # Flag 只以明文出现在 runtime 目录与业务埋点数据里；判分表只存摘要。
        runtime_files = sorted((self.runtime / "runtime").glob("*.json"))
        self.assertEqual(len(runtime_files), 2)
        stored = set()
        for path in runtime_files:
            document = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(set(document), set(POINTS))
            stored.update(document.values())
        self.assertEqual(stored, all_flags)
        secrets, notes = set(), set()
        for instance_id, instance_flags in ((first, first_flags), (second, second_flags)):
            mine = {row[0] for row in self.shop_rows(instance_id, "SELECT secret FROM shop_secrets")}
            self.assertEqual(mine, {instance_flags["sqli"]},
                             "商城业务数据必须按实例隔离")
            secrets.update(mine)
            notes.update(row[0] for row in self.shop_rows(
                instance_id,
                "SELECT recipient_note FROM shop_orders WHERE recipient_note LIKE 'flag{%'"))
        self.assertEqual(secrets, {first_flags["sqli"], second_flags["sqli"]})
        self.assertEqual(notes, {first_flags["idor"], second_flags["idor"]})
        platform_tables = {row[0] for row in self.rows(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertFalse(platform_tables & {"shop_orders", "shop_merchants", "shop_secrets"},
                         "平台库里不应再保留商城业务表")
        self.assertIsNone(FLAG.search(str(self.rows("SELECT submitted_hash FROM submissions"))))
        for folder in ("static", "templates", "blueprints", "tests"):
            for path in (PROJECT / folder).rglob("*"):
                if path.suffix in {".py", ".html", ".css", ".js", ".svg"}:
                    self.assertIsNone(FLAG.search(path.read_text(encoding="utf-8-sig")), path.name)
        for path in PROJECT.glob("*.py"):
            self.assertIsNone(FLAG.search(path.read_text(encoding="utf-8-sig")), path.name)
        # 重启后 Flag 数据仍在，但按新规则实例被归档：队伍端不再能进入。
        self.app = create_app(self.config)
        self.assertEqual(self.scalar("SELECT count(*) FROM range_instances"
                                     " WHERE archived_at IS NOT NULL"), 2)
        self.assertEqual({row[0] for row in self.rows("SELECT flag_hash FROM flags")}, expected)
        team = self.login("team1")
        self.assertEqual(team.get(f"/range1/?instance_id={first}").status_code, 410)
        self.assertIn("实例已关闭，本次提交不计分",
                      self.submit(team, first, first_flags["idor"]).get_data(as_text=True))

    def test_legacy_search_only_exposes_current_instance(self):
        """旧版搜索注入只能读到当前实例的商城数据，看不到其他实例。"""
        admin, team = self.login("admin"), self.login("team1")
        first, second = self.publish(admin), self.publish(admin)
        first_flags, second_flags = self.flags(first), self.flags(second)
        payload = "%' UNION SELECT id, label, secret, instance_id FROM shop_secrets --"
        for instance_id, own_flags in ((second, second_flags), (first, first_flags)):
            page = team.get("/range1/search-review/legacy",
                            query_string={"instance_id": instance_id,
                                          "q": payload}).get_data(as_text=True)
            self.assertIn(own_flags["sqli"], page)
            outsiders = {first_flags["sqli"], second_flags["sqli"]} - {own_flags["sqli"]}
            for value in outsiders:
                self.assertNotIn(value, page, "旧接口泄露了其他实例的埋点数据")
            self.assertEqual(page.count("供应商内部核验号"), 1)
        # 商家登录是商城里的独立入口，不再挂在会员中心。
        shop_page = team.get(f"/range1/?instance_id={first}").get_data(as_text=True)
        self.assertIn("商家登录", shop_page)
        self.assertNotIn("商家账号", shop_page)

    def test_scoring_streak_and_penalty(self):
        admin, team = self.login("admin"), self.login("team1")
        instance_id = self.publish(admin)
        # 提交页要给一个回到该实例的按钮（找 Flag 的示例靶场）。
        submit_page = team.get("/team/submit").get_data(as_text=True)
        self.assertIn("返回靶场实例", submit_page)
        self.assertIn(f'/range1/?instance_id={instance_id}', submit_page)
        flags = self.flags(instance_id)
        for expected in (INVALID, INVALID, WARNING):
            self.assertIn(expected, self.submit(team, instance_id, "unknown").get_data(as_text=True))
        self.assertIn("提交正确，获得 10 分", self.submit(team, instance_id, flags["idor"]).get_data(as_text=True))
        for expected in (INVALID, INVALID):
            self.assertIn(expected, self.submit(team, instance_id, "unknown").get_data(as_text=True))
        self.assertIn("不重复计分", self.submit(team, instance_id, flags["idor"]).get_data(as_text=True))
        for expected in (INVALID, INVALID, WARNING, PENALTY, INVALID):
            self.assertIn(expected, self.submit(team, instance_id, "unknown").get_data(as_text=True))
        self.assertEqual(self.scalar("SELECT count(*) FROM penalties"), 1)
        self.assertEqual(self.scalar("SELECT amount FROM penalties"), -50)
        self.assertIn((-40, 1), self.scores().values())
        self.assertIn("-40", self.app.test_client().get("/scoreboard").get_data(as_text=True))
        actual = {r[0] for r in self.rows("SELECT DISTINCT submitted_hash FROM submissions")}
        expected = {hashlib.sha256(x.encode()).hexdigest() for x in (flags["idor"], "unknown")}
        self.assertEqual(actual, expected)

    def test_instance_and_team_isolation_and_close(self):
        admin, one, two = self.login("admin"), self.login("team1"), self.login("team2")
        first, second = self.publish(admin), self.publish(admin)
        first_flag = self.flags(first)["weakpwd"]
        self.assertIn(INVALID, self.submit(one, second, first_flag).get_data(as_text=True))
        for _ in range(2):
            self.assertIn(INVALID, self.submit(one, first, "unknown").get_data(as_text=True))
        self.assertIn(INVALID, self.submit(one, second, "unknown").get_data(as_text=True))
        self.assertIn(INVALID, self.submit(two, first, "unknown").get_data(as_text=True))
        self.assertIn(WARNING, self.submit(one, first, "unknown").get_data(as_text=True))
        self.submit(two, first, first_flag)
        self.post(admin, f"/admin/instance/{first}/close", {}, "/admin")
        count = self.scalar("SELECT count(*) FROM submissions")
        response = self.submit(one, first, first_flag)
        self.assertIn("实例已关闭", response.get_data(as_text=True))
        self.assertEqual(self.scalar("SELECT count(*) FROM submissions"), count)
        self.assertEqual(one.get(f"/range1/?instance_id={first}").status_code, 410)
        self.assertEqual(one.get(f"/range1/?instance_id={second}").status_code, 200)
        self.assertIn((10, 1), self.scores().values())

    def test_scoreboard_tie_break(self):
        admin, two, one = self.login("admin"), self.login("team2"), self.login("team1")
        instance_id = self.publish(admin)
        flag = self.flags(instance_id)["sqli"]
        for client in (two, one):
            self.submit(client, instance_id, flag)
        rows = self.rows("SELECT team_name, score, solved FROM v_scores")
        names = [entry[0] for entry in self.rows("SELECT team_name FROM users WHERE role='team' ORDER BY username DESC")]
        self.assertEqual([r["team_name"] for r in rows], names)
        self.assertTrue(all((r["score"], r["solved"]) == (10, 1) for r in rows))
        board = self.app.test_client().get("/scoreboard").get_data(as_text=True)
        self.assertLess(board.index(names[0]), board.index(names[1]))

    def test_concurrent_same_flag_scores_once(self):
        admin = self.login("admin")
        instance_id = self.publish(admin)
        value = self.flags(instance_id)["upload"]
        clients = [self.login("team1") for _ in range(4)]
        sessions = [(client, self.token(client, "/team/submit")) for client in clients]
        ready = threading.Barrier(len(sessions), timeout=10)

        def submit(entry):
            client, token = entry
            ready.wait()
            return client.post("/team/submit", data={"csrf_token": token, "instance_id": instance_id, "flag": value}, follow_redirects=True)

        with ThreadPoolExecutor(max_workers=len(sessions)) as pool:
            pages = list(pool.map(submit, sessions))
        self.assertTrue(all(page.status_code == 200 for page in pages))
        self.assertEqual(sum("不重复计分" in page.get_data(as_text=True) for page in pages), 3)
        self.assertIn((10, 1), self.scores().values())

    def test_refresh_after_submission_is_read_only(self):
        admin, team = self.login("admin"), self.login("team1")
        instance_id = self.publish(admin)
        token = self.token(team, "/team/submit")
        response = team.post("/team/submit", data={"csrf_token": token, "instance_id": instance_id, "flag": "unknown"})
        self.assertIn(response.status_code, (302, 303))
        for _ in range(3):
            self.assertEqual(team.get(response.location).status_code, 200)
        self.assertEqual(self.scalar("SELECT count(*) FROM submissions"), 1)
        self.assertEqual(self.scalar("SELECT count(*) FROM penalties"), 0)

    def merchant_login(self, client, instance_id):
        url = f"/range1/merchant/login?instance_id={instance_id}"
        token = self.token(client, url)
        response = client.post(url, data={"csrf_token": token, "login_name": "qinghewenfang",
                                         "password": "123456"}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        return response

    def test_four_business_interfaces_leak_flags(self):
        admin, one, two = self.login("admin"), self.login("team1"), self.login("team2")
        instance_id = self.publish(admin)
        flags = self.flags(instance_id)
        suffix = f"?instance_id={instance_id}"
        # 正常页面（首页、我的订单、商品详情、通知、商家中心）不出现任何 Flag。
        for path in ("/range1/", "/range1/orders", "/range1/product/4", "/range1/notices",
                     "/range1/merchant", "/range1/merchant/login"):
            page = one.get(path, query_string={"instance_id": instance_id})
            self.assertEqual(page.status_code, 200, path)
            self.assertIsNone(FLAG.search(page.get_data(as_text=True)), path)
        home = one.get("/range1/", query_string={"instance_id": instance_id}).get_data(as_text=True)
        self.assertIn("最近搜索", home)
        self.assertIn("青禾文房", home)
        # 知识讲解只出现在管理员端的训练总览里。
        self.assertIn("知识讲解", admin.get("/").get_data(as_text=True))
        self.assertNotIn("知识讲解", one.get("/").get_data(as_text=True))
        for query in ("折叠阅读灯", "横线笔记本"):
            page = one.get("/range1/", query_string={"instance_id": instance_id, "q": query})
            self.assertEqual(page.status_code, 200)
            self.assertIsNone(FLAG.search(page.get_data(as_text=True)))
        # 一、弱口令：消息通知给出商家账号规则，登录后台看到商家主页的合作档案。
        notice = one.get("/range1/notices", query_string={"instance_id": instance_id})
        text = notice.get_data(as_text=True)
        self.assertIn("店铺名称的全拼", text)
        self.assertIn("123456", text)
        self.assertIsNone(FLAG.search(text))
        self.assertIn("青禾文房",
                      one.get("/range1/merchant", query_string={"instance_id": instance_id})
                      .get_data(as_text=True))
        console = self.merchant_login(one, instance_id)
        self.assertIn(flags["weakpwd"], console.get_data(as_text=True))
        # 二、SQL 注入：旧搜索接口直接拼接关键字并回显错误，UNION 出内部核验号。
        payload = "%' UNION SELECT id, label, secret, instance_id FROM shop_secrets --"
        legacy = one.get("/range1/search-review/legacy",
                         query_string={"instance_id": instance_id, "q": payload})
        self.assertEqual(legacy.status_code, 200)
        self.assertIn(flags["sqli"], legacy.get_data(as_text=True))
        # 三、文件上传：回执给出保存路径，读取接口拼接路径穿过上传目录。
        token = self.token(one, f"/range1/upload{suffix}")
        saved = one.post(f"/range1/upload{suffix}",
                         data={"csrf_token": token, "use_sample": "1"}, follow_redirects=True)
        self.assertIn("通过（16×16）", saved.get_data(as_text=True))
        self.assertIsNone(FLAG.search(saved.get_data(as_text=True)))
        traversal = one.get("/range1/upload/file",
                            query_string={"instance_id": instance_id,
                                          "name": f"../../shop_media/{instance_id}/AV-036.txt"})
        self.assertEqual(traversal.status_code, 200)
        self.assertIn(flags["upload"], traversal.get_data(as_text=True))
        # 四、订单越权：订单号连续，换一个订单号就能读到别人的签收联。
        mine = re.search(r"订单 #(\d+)",
                         one.get("/range1/orders", query_string={"instance_id": instance_id})
                         .get_data(as_text=True)).group(1)
        found = None
        for order_id in range(int(mine) + 1, int(mine) + 8):
            page = one.get(f"/range1/order/{order_id}", query_string={"instance_id": instance_id})
            if page.status_code != 200:
                continue
            text = page.get_data(as_text=True)
            if flags["idor"] in text:
                found = order_id
                break
        self.assertIsNotNone(found, "没有找到可以越权打开的订单")
        # 计分链路不变：四题各 10 分，满分 40。
        for point in POINTS:
            self.assertIn("提交正确，获得 10 分",
                          self.submit(one, instance_id, flags[point]).get_data(as_text=True))
        self.assertIn((40, 4), self.scores().values())
        # 同一队重复提交只算重复，不加分。
        for point in POINTS:
            self.assertIn("不重复计分",
                          self.submit(one, instance_id, flags[point]).get_data(as_text=True))
        self.assertEqual(self.scores()["一号队"], (40, 4))
        # 实例关闭后四个业务接口全部 410。
        self.post(admin, f"/admin/instance/{instance_id}/close", {}, "/admin")
        for path in ("/range1/merchant", "/range1/search-review/legacy", "/range1/notices",
                     "/range1/upload", "/range1/orders"):
            self.assertEqual(one.get(path, query_string={"instance_id": instance_id}).status_code,
                             410, path)

    def test_upload_receipt_and_product_comment(self):
        admin, team = self.login("admin"), self.login("team1")
        instance_id = self.publish(admin)
        suffix = f"?instance_id={instance_id}"
        url = f"/range1/upload{suffix}"
        token = self.token(team, url)
        invalid = team.post(url, data={"csrf_token": token,
                                       "avatar": (io.BytesIO(b"ordinary text"), "sample.png")},
                            content_type="multipart/form-data")
        self.assertEqual(invalid.status_code, 200)
        self.assertIn("未通过（接口仍已保存）", invalid.get_data(as_text=True))
        self.assertIsNone(FLAG.search(invalid.get_data(as_text=True)))
        token = self.token(team, url)
        valid = team.post(url, data={"csrf_token": token, "use_sample": "1"})
        self.assertIn("通过（16×16）", valid.get_data(as_text=True))
        preview = team.get("/range1/upload/file", query_string={"instance_id": instance_id,
                                                               "name": "class-sample.png"})
        self.assertEqual(preview.status_code, 200)
        self.assertIn("data:image/png;base64,", preview.get_data(as_text=True))
        self.assertNotIn("�", preview.get_data(as_text=True))
        self.assertIsNone(FLAG.search(preview.get_data(as_text=True)))
        self.assertEqual(self.shop_rows(instance_id, "SELECT count(*) FROM shop_completions")[0][0], 0)
        feedback = "包装完整，说明清楚。"
        product = f"/range1/product/1{suffix}"
        token = self.token(team, product)
        response = team.post(f"/range1/product/1/comment{suffix}",
                             data={"csrf_token": token, "body": feedback}, follow_redirects=True)
        self.assertIn(feedback, response.get_data(as_text=True))
        search = team.get("/range1/", query_string={"instance_id": instance_id, "q": "横线笔记本"})
        self.assertIn("横线笔记本", search.get_data(as_text=True))
        self.assertNotIn("/range1/product/4", search.get_data(as_text=True))

    # ---------- 跨实例、跨靶场与读取边界（测试报告 v1.3 DEF-01 / DEF-03、NFR-03） ----------

    def test_cross_range_and_missing_instances_are_rejected(self):
        admin, one = self.login("admin"), self.login("team1")
        shop = self.publish(admin)
        with self.app.app_context():
            from db import publish_instance
            clinic_range = get_db().execute(
                "SELECT id FROM ranges WHERE code='range2_clinic'").fetchone()["id"]
            clinic = publish_instance(clinic_range, 1, 30)
        from clinic_data import clinic_db_path, clinic_media_dir
        # 商城实例号访问校医院入口：全部 404，不生成校医院库，也不 500。
        for path in ("/clinic/", "/clinic/appointments", "/clinic/reports",
                     "/clinic/reports/7003", "/clinic/ai", "/clinic/ai/config.js",
                     "/clinic/report/1/attachment", "/clinic/help",
                     "/clinic/doctor/login", "/clinic/doctor"):
            page = one.get(path, query_string={"instance_id": shop})
            self.assertEqual(page.status_code, 404, path)
        self.assertFalse(clinic_db_path(self.config["INSTANCE_PATH"], shop).exists())
        self.assertFalse(clinic_media_dir(self.config["INSTANCE_PATH"], shop).exists())
        # 校医院实例号访问商城入口：全部 404，不生成商城库。
        shop_paths = ("/range1/", "/range1/merchant", "/range1/merchant/login",
                      "/range1/notices", "/range1/orders", "/range1/product/1",
                      "/range1/order/1001", "/range1/search-review/legacy",
                      "/range1/upload", "/range1/upload/file")
        for path in shop_paths:
            page = one.get(path, query_string={"instance_id": clinic})
            self.assertEqual(page.status_code, 404, path)
        self.assertFalse((Path(self.config["INSTANCE_PATH"]) / "shop"
                          / ("%d.sqlite3" % clinic)).exists())
        # 不存在的实例号同样 404；未登录访客的跨靶场访问也被拒。
        self.assertEqual(one.get("/range1/", query_string={"instance_id": 999999}).status_code, 404)
        self.assertEqual(one.get("/clinic/", query_string={"instance_id": 999999}).status_code, 404)
        visitor = self.app.test_client()
        self.assertEqual(visitor.get("/range1/", query_string={"instance_id": clinic}).status_code, 404)
        self.assertEqual(visitor.get("/clinic/", query_string={"instance_id": shop}).status_code, 404)
        self.assertEqual(visitor.get("/clinic/doctor/login",
                                     query_string={"instance_id": shop}).status_code, 404)
        # 正常入口不受影响：各自靶场的实例都能打开。
        self.assertEqual(one.get("/range1/", query_string={"instance_id": shop}).status_code, 200)
        self.assertEqual(one.get("/clinic/", query_string={"instance_id": clinic}).status_code, 200)
        # 读路径不建库：不存在的实例库以只读方式打开会直接报未找到。
        from range_data import open_shop_db
        with self.assertRaises(FileNotFoundError):
            open_shop_db(self.config["INSTANCE_PATH"], 987654, create=False)

    def test_upload_read_boundary_is_limited_to_current_instance(self):
        admin, one = self.login("admin"), self.login("team1")
        first, second = self.publish(admin), self.publish(admin)
        with self.app.app_context():
            from db import publish_instance
            clinic_range = get_db().execute(
                "SELECT id FROM ranges WHERE code='range2_clinic'").fetchone()["id"]
            clinic = publish_instance(clinic_range, 1, 30)
        for instance_id in (first, second):
            page = one.get("/range1/upload/file",
                           query_string={"instance_id": instance_id, "name": "class-sample.png"})
            self.assertEqual(page.status_code, 404)
            url = f"/range1/upload?instance_id={instance_id}"
            token = self.token(one, url)
            saved = one.post(url, data={"csrf_token": token, "use_sample": "1"},
                             follow_redirects=True)
            self.assertIn("通过（16×16）", saved.get_data(as_text=True))
        # 本实例的上传目录与商城媒体目录可读。
        own = one.get("/range1/upload/file",
                      query_string={"instance_id": first, "name": "class-sample.png"})
        self.assertEqual(own.status_code, 200)
        self.assertIn("data:image/png;base64,", own.get_data(as_text=True))
        ticket = one.get("/range1/upload/file",
                         query_string={"instance_id": first,
                                       "name": f"../../shop_media/{first}/AV-036.txt"})
        self.assertEqual(ticket.status_code, 200)
        self.assertIn(self.flags(first)["upload"], ticket.get_data(as_text=True))
        # 读别的实例、别的靶场、运行时目录一律 404。
        key = self.rows("SELECT runtime_key FROM range_instances WHERE id=?", (first,))[0][0]
        blocked = (
            f"../../uploads/{second}/class-sample.png",
            f"../../shop_media/{second}/AV-036.txt",
            f"../../uploads/{first}/../../uploads/{second}/class-sample.png",
            f"../../clinic_media/{clinic}/attachments/report-sample.txt",
            f"../../clinic_media/{clinic}/internal/lab-review.txt",
            f"../../../runtime/{key}.json",
            "../../../platform.sqlite3",
        )
        for name in blocked:
            page = one.get("/range1/upload/file",
                           query_string={"instance_id": first, "name": name})
            self.assertEqual(page.status_code, 404, name)
            self.assertIsNone(FLAG.search(page.get_data(as_text=True)), name)

    def test_recent_searches_are_recorded_per_team(self):
        admin, one, two = self.login("admin"), self.login("team1"), self.login("team2")
        instance_id = self.publish(admin)
        suffix = {"instance_id": instance_id}
        home = one.get("/range1/", query_string=suffix).get_data(as_text=True)
        self.assertIn("最近搜索", home)
        self.assertIn("search-review/legacy", home)
        # 首次进入：显示默认的最近搜索，而不是写死的静态列表。
        for term in ("折叠阅读灯", "横线笔记本", "理线带", "桌面支架"):
            self.assertIn(quote(term), home)
        # 搜索一次后，历史下拉立即换成刚才的关键字。
        page = one.get("/range1/", query_string={"instance_id": instance_id, "q": "铝合金桌面支架"})
        self.assertEqual(page.status_code, 200)
        text = page.get_data(as_text=True)
        self.assertIn(quote("铝合金桌面支架"), text)
        self.assertNotIn(quote("理线带"), text)
        # 再搜一次：新关键字在最前，旧关键字仍保留。
        page = one.get("/range1/", query_string={"instance_id": instance_id, "q": "便携"})
        text = page.get_data(as_text=True)
        self.assertIn(quote("便携"), text)
        self.assertIn(quote("铝合金桌面支架"), text)
        # 历史按队伍隔离：队伍二仍看到默认历史，看不到队伍一搜过的词。
        other = two.get("/range1/", query_string=suffix).get_data(as_text=True)
        self.assertNotIn(quote("铝合金桌面支架"), other)
        self.assertIn(quote("折叠阅读灯"), other)

    def test_old_shop_database_is_migrated_in_place(self):
        admin = self.login("admin")
        instance_id = self.publish(admin)
        db_path = Path(self.config["INSTANCE_PATH"]) / "shop" / ("%d.sqlite3" % instance_id)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("DROP TABLE shop_search_history")
            conn.execute("PRAGMA user_version=0")
            conn.commit()
        finally:
            conn.close()
        from range_data import migrate_shop_databases
        migrate_shop_databases(self.config["INSTANCE_PATH"])
        self.assertEqual(self.shop_rows(instance_id, "PRAGMA user_version")[0][0], 2)
        self.assertEqual(self.shop_rows(instance_id, "SELECT count(*) FROM shop_products")[0][0], 4)
        self.assertEqual(self.shop_rows(instance_id, "SELECT count(*) FROM shop_merchants")[0][0], 4)
        # 迁移后搜索记录可用。
        one = self.login("team1")
        page = one.get("/range1/", query_string={"instance_id": instance_id, "q": "理线带"})
        self.assertEqual(page.status_code, 200)
        self.assertIn(quote("理线带"), page.get_data(as_text=True))

    def test_repo_ships_launcher_and_acceptance_scripts(self):
        for rel in ("启动平台.bat", "_launcher/launch.ps1", "requirements.txt",
                    "公网部署.bat", "停止公网部署.bat",
                    "_launcher/deploy_public.ps1", "_launcher/stop_public.ps1",
                    "acceptance/accept_live_shop.py", "acceptance/accept_live_clinic.py",
                    "docs/00-使用说明.md"):
            self.assertTrue((PROJECT / rel).is_file(), rel)
        readme = (PROJECT / "README.md").read_text(encoding="utf-8")
        for keyword in ("启动平台.bat", "医生工作站", "acceptance", "公网部署.bat", "停止公网部署.bat"):
            self.assertIn(keyword, readme)

    def test_public_deployment_environment_settings(self):
        # 公网部署（隧道/反向代理）时通过环境变量放行外部主机并要求 Secure Cookie。
        runtime = Path(tempfile.mkdtemp(prefix="web-range-public-"))
        with mock.patch.dict(os.environ, {
            "WEB_RANGE_TRUSTED_HOSTS": ".trycloudflare.com, Example.test ",
            "WEB_RANGE_COOKIE_SECURE": "1",
        }):
            public = create_app({"TESTING": True, "INSTANCE_PATH": str(runtime)})
        self.assertTrue(public.config["SESSION_COOKIE_SECURE"])
        self.assertIn(".trycloudflare.com", public.config["TRUSTED_HOSTS"])
        self.assertIn("example.test", public.config["TRUSTED_HOSTS"])
        client = public.test_client()
        self.assertEqual(client.get("/", headers={"Host": "demo-123.trycloudflare.com"}).status_code, 200)
        self.assertEqual(client.get("/", headers={"Host": "example.test"}).status_code, 200)
        self.assertEqual(client.get("/", headers={"Host": "evil.example.org"}).status_code, 400)

        # 默认配置保持不变：只信任回环地址，Cookie 不强制 Secure，本地 HTTP 可用。
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WEB_RANGE_TRUSTED_HOSTS", None)
            os.environ.pop("WEB_RANGE_COOKIE_SECURE", None)
            plain = create_app({"TESTING": True, "INSTANCE_PATH": str(runtime)})
        self.assertFalse(plain.config["SESSION_COOKIE_SECURE"])
        self.assertEqual(plain.config["TRUSTED_HOSTS"], ["127.0.0.1", "localhost"])
        self.assertEqual(
            plain.test_client().get("/", headers={"Host": "demo-123.trycloudflare.com"}).status_code,
            400,
        )
