"""倒计时与到期结算测试。运行方式同现有测试：
python -m unittest discover -s tests -v
全部使用独立临时比赛数据，不影响快照自带的 instance。"""

import json
import secrets
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import mkdtemp

from werkzeug.security import generate_password_hash

from app import create_app
from db import (RANGE_POINTS, SCHEMA, get_db, publish_instance, read_flag,
                settle_expired_instances)

POINTS = RANGE_POINTS["range1_jd_shop"]
CLOSED_TEXT = "实例已关闭"


def parse_timestamp(text):
    return datetime.strptime(text[:23], "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)


class CountdownSettlementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test_root = Path(mkdtemp(prefix="web-range-countdown-"))

    def setUp(self):
        self.runtime = self.test_root / self._testMethodName
        self.config = {"TESTING": True, "INSTANCE_PATH": str(self.runtime)}
        self.app = create_app(self.config)

    def query(self, sql, params=()):
        with self.app.app_context():
            return get_db().execute(sql, params).fetchall()

    def scalar(self, sql, params=()):
        return self.query(sql, params)[0][0]

    def publish(self, duration=None):
        with self.app.app_context():
            admin_id = get_db().execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
            kwargs = {} if duration is None else {"duration_minutes": duration}
            instance_id = publish_instance(1, admin_id, **kwargs)
        return instance_id

    def flags(self, instance_id):
        with self.app.app_context():
            return {point: read_flag(instance_id, point) for point in POINTS}

    def force_expiry(self, instance_id):
        with self.app.app_context():
            get_db().execute("UPDATE range_instances SET deadline=? WHERE id=?",
                             ("2000-01-01 00:00:00.000", instance_id))

    def login(self, name):
        client = self.app.test_client()
        role = "admin" if name == "admin" else "team"
        password = "admin123" if role == "admin" else "team123"
        page = client.get(f"/{role}/login")
        token = None
        for line in page.get_data(as_text=True).splitlines():
            if 'name="csrf_token"' in line:
                token = line.split('value="')[1].split('"')[0]
                break
        self.assertTrue(token, f"缺少表单令牌 {role}")
        response = client.post(f"/{role}/login", data={"username": name, "password": password,
                                                       "csrf_token": token},
                               follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        return client

    def csrf(self, client, url):
        page = client.get(url)
        token = None
        for line in page.get_data(as_text=True).splitlines():
            if 'name="csrf_token"' in line:
                token = line.split('value="')[1].split('"')[0]
                break
        self.assertTrue(token, f"缺少表单令牌 {url}")
        return token

    def publish_http(self, admin, fields):
        token = self.csrf(admin, "/admin/publish")
        return admin.post("/admin/publish", data={"csrf_token": token, **fields},
                          follow_redirects=True)

    def submit_http(self, team, instance_id, value):
        token = self.csrf(team, "/team/submit")
        return team.post("/team/submit", data={"csrf_token": token, "instance_id": instance_id,
                                               "flag": value}, follow_redirects=True)

    def settlements_of(self, instance_id):
        with self.app.app_context():
            row = get_db().execute(
                "SELECT id, settled_at, team_count FROM instance_settlements WHERE instance_id=?",
                (instance_id,)).fetchone()
            if row is None:
                return None
            rows = get_db().execute(
                "SELECT rank, team_name, score, solved FROM settlement_rows"
                " WHERE settlement_id=? ORDER BY rank", (row["id"],)).fetchall()
        return {"count": row["team_count"], "rows": rows}

    def test_publish_sets_deadline_default_and_custom(self):
        admin = self.login("admin")
        # 默认时长：不带时长字段发布。
        default_id = self.publish_http(admin, {"range_id": 1})
        self.assertEqual(default_id.status_code, 200)
        self.assertIn("15 分钟", default_id.get_data(as_text=True))
        # 预置时长与自定义时长。
        preset_id = self.publish_http(admin, {"range_id": 1, "duration_minutes": 30})
        self.assertEqual(preset_id.status_code, 200)
        self.assertIn("30 分钟", preset_id.get_data(as_text=True))
        custom_id = self.publish_http(admin, {"range_id": 1, "duration_minutes": "custom",
                                              "custom_minutes": 45})
        self.assertEqual(custom_id.status_code, 200)
        self.assertIn("45 分钟", custom_id.get_data(as_text=True))
        rows = {row["id"]: row for row in self.query(
            "SELECT id, published_at, deadline FROM range_instances")}
        now = datetime.now(timezone.utc)
        self.assertEqual(sorted(rows), [1, 2, 3])
        for row in rows.values():
            self.assertIsNotNone(row["deadline"])
        deadline_default = parse_timestamp(rows[1]["deadline"])
        deadline_preset = parse_timestamp(rows[2]["deadline"])
        deadline_custom = parse_timestamp(rows[3]["deadline"])
        for deadline, minutes in ((deadline_default, 15), (deadline_preset, 30),
                                  (deadline_custom, 45)):
            delta = deadline - now
            self.assertGreater(delta, timedelta(minutes=minutes - 1))
            self.assertLess(delta, timedelta(minutes=minutes + 1))
        # 无效时长被拒绝。
        for bad in ({"range_id": 1, "duration_minutes": "abc"},
                    {"range_id": 1, "duration_minutes": "0"},
                    {"range_id": 1, "duration_minutes": "custom", "custom_minutes": ""},
                    {"range_id": 1, "duration_minutes": "custom", "custom_minutes": "10081"}):
            response = self.publish_http(admin, bad)
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.scalar("SELECT count(*) FROM range_instances"), 3)

    def test_admin_page_shows_remaining_time(self):
        instance_id = self.publish(30)
        admin = self.login("admin")
        html = admin.get("/admin").get_data(as_text=True)
        self.assertIn("剩余", html)
        self.assertIn("截止时间", html)
        self.assertIn('data-countdown="', html)
        row = self.query("SELECT deadline FROM range_instances WHERE id=?", (instance_id,))[0]
        epoch = int(parse_timestamp(row["deadline"]).timestamp() * 1000)
        self.assertIn(f'data-countdown="{epoch}"', html)
        remaining = self.query(
            "SELECT remaining_seconds FROM (SELECT id,"
            " CAST((julianday(deadline) - julianday('now')) * 86400 AS INTEGER) AS remaining_seconds"
            " FROM range_instances) WHERE id=?", (instance_id,))[0][0]
        self.assertTrue(1700 <= remaining <= 1800, remaining)

    def test_expiry_closes_only_that_instance_and_settles_once(self):
        admin = self.login("admin")
        team = self.login("team1")
        first = self.publish(1)
        second = self.publish(1)
        flags_first = self.flags(first)
        flags_second = self.flags(second)
        self.assertIn("提交正确，获得 10 分",
                      self.submit_http(team, first, flags_first["idor"]).get_data(as_text=True))
        self.assertIn("提交正确，获得 10 分",
                      self.submit_http(team, second, flags_second["idor"]).get_data(as_text=True))
        submissions_before = self.scalar("SELECT count(*) FROM submissions")

        # 第一个实例到期：任意请求触发结算，只关闭它。
        self.force_expiry(first)
        self.assertEqual(admin.get("/admin").status_code, 200)
        self.assertEqual(self.scalar("SELECT status FROM range_instances WHERE id=?", (first,)),
                         "closed")
        self.assertEqual(self.scalar("SELECT status FROM range_instances WHERE id=?", (second,)),
                         "running")

        # 到期实例停止接受新提交，且不落库。
        response = self.submit_http(team, first, flags_first["sqli"])
        self.assertIn(CLOSED_TEXT, response.get_data(as_text=True))
        self.assertEqual(self.scalar("SELECT count(*) FROM submissions"), submissions_before)

        # 另一实例仍可提交。
        self.assertIn("提交正确，获得 10 分",
                      self.submit_http(team, second, flags_second["sqli"]).get_data(as_text=True))

        # 结算只进行一次：页面反复请求、重复结算调用均不产生新快照。
        settlement = self.settlements_of(first)
        self.assertIsNotNone(settlement)
        self.assertEqual(settlement["count"], 2)  # team1、team2
        rows_before = len(settlement["rows"])
        for _ in range(3):
            admin.get("/admin")
            admin.get(f"/settlement/{first}")
            with self.app.app_context():
                settle_expired_instances()
        self.assertEqual(len(self.settlements_of(first)["rows"]), rows_before)
        self.assertEqual(self.scalar("SELECT count(*) FROM instance_settlements"), 1)
        self.assertIsNone(self.settlements_of(second))

        # 成绩保留，总榜不变：一号队本场 10 分，另一实例两题 20 分，共 30 分。
        board = self.app.test_client().get("/scoreboard").get_data(as_text=True)
        self.assertIn("一号队", board)
        self.assertIn("30", board)

        # 重启会清空对战现场：两个实例都被归档，各自只保留一份结算快照。
        self.app = create_app(self.config)
        self.assertEqual(self.scalar("SELECT status FROM range_instances WHERE id=?", (first,)),
                         "closed")
        self.assertEqual(self.scalar("SELECT status FROM range_instances WHERE id=?", (second,)),
                         "closed")
        for instance_id in (first, second):
            self.assertIsNotNone(
                self.query("SELECT archived_at FROM range_instances WHERE id=?",
                           (instance_id,))[0]["archived_at"])
            self.assertEqual(self.scalar("SELECT count(*) FROM instance_settlements"
                                         " WHERE instance_id=?", (instance_id,)), 1)
        self.assertEqual(self.scalar("SELECT count(*) FROM instance_settlements"), 2)
        # 归档实例不再计入总榜，队伍端也打不开。
        self.assertEqual(self.scalar("SELECT sum(score) FROM v_scores"), 0)
        self.assertEqual(team.get(f"/range1/?instance_id={second}").status_code, 410)

    def test_restart_then_expiry_settles_once(self):
        # 到期发生在重启之后：重启后的首个请求按原截止时间结算。
        instance_id = self.publish(1)
        self.force_expiry(instance_id)
        self.app = create_app(self.config)  # 模拟重启
        self.assertEqual(self.login("admin").get("/admin").status_code, 200)
        self.assertEqual(self.scalar("SELECT status FROM range_instances WHERE id=?", (instance_id,)),
                         "closed")
        self.assertEqual(self.scalar("SELECT count(*) FROM instance_settlements"), 1)
        rows = self.settlements_of(instance_id)["rows"]
        self.assertEqual(len(rows), 2)
        # 再重启与重复请求，结算仍只有一份。
        self.app = create_app(self.config)
        self.login("admin").get("/admin")
        self.assertEqual(self.scalar("SELECT count(*) FROM instance_settlements"), 1)

    def test_settlement_page_shows_round_ranking(self):
        admin = self.login("admin")
        team1 = self.login("team1")
        team2 = self.login("team2")
        instance_id = self.publish(1)
        flags = self.flags(instance_id)
        # 一号队解出两题得 20 分；二号队解出一题得 10 分。
        for client, values in ((team1, (flags["weakpwd"], flags["sqli"])),
                               (team2, (flags["idor"],))):
            for value in values:
                self.assertIn("提交正确，获得 10 分",
                              self.submit_http(client, instance_id, value).get_data(as_text=True))
        # 手动关闭同样结算。
        token = self.csrf(admin, "/admin")
        response = admin.post(f"/admin/instance/{instance_id}/close",
                              data={"csrf_token": token}, follow_redirects=True)
        self.assertIn("已关闭并结算", response.get_data(as_text=True))
        settlement = self.settlements_of(instance_id)
        self.assertIsNotNone(settlement)
        self.assertEqual([row["team_name"] for row in settlement["rows"]], ["一号队", "二号队"])
        self.assertEqual([row["score"] for row in settlement["rows"]], [20, 10])
        page = self.login("team1").get(f"/settlement/{instance_id}")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("本场排名", html)
        self.assertIn("一号队", html)
        self.assertIn("20", html)
        self.assertLess(html.index("一号队"), html.index("二号队"))
        # 重复关闭不重复结算。
        token = self.csrf(admin, "/admin")
        admin.post(f"/admin/instance/{instance_id}/close", data={"csrf_token": token})
        self.assertEqual(self.scalar("SELECT count(*) FROM instance_settlements"), 1)
        self.assertEqual(len(self.settlements_of(instance_id)["rows"]), 2)
        # 关闭后不再接受提交。
        self.assertIn(CLOSED_TEXT, self.submit_http(team1, instance_id,
                                                    flags["upload"]).get_data(as_text=True))
        # 没有结算记录的实例返回 404。
        other = self.publish(1)
        self.assertEqual(self.login("team1").get(f"/settlement/{other}").status_code, 404)
        self.assertEqual(self.login("team1").get("/settlement/9999").status_code, 404)

    def test_legacy_instance_without_deadline_keeps_running(self):
        # 快照中未设时限的进行中实例：不参与到期结算，页面显示“未设时限”。
        instance_id = self.publish(1)
        with self.app.app_context():
            get_db().execute("UPDATE range_instances SET deadline=NULL WHERE id=?", (instance_id,))
        admin = self.login("admin")
        html = admin.get("/admin").get_data(as_text=True)
        self.assertIn("未设时限", html)
        team = self.login("team1")
        self.assertIn("提交正确，获得 10 分",
                      self.submit_http(team, instance_id,
                                       self.flags(instance_id)["weakpwd"]).get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(settle_expired_instances(), 0)
        self.assertEqual(self.scalar("SELECT status FROM range_instances WHERE id=?", (instance_id,)),
                         "running")
        # 管理员手动关闭时正常结算。
        token = self.csrf(admin, "/admin")
        admin.post(f"/admin/instance/{instance_id}/close", data={"csrf_token": token})
        self.assertEqual(self.scalar("SELECT status FROM range_instances WHERE id=?", (instance_id,)),
                         "closed")
        self.assertIsNotNone(self.settlements_of(instance_id))

    def test_old_schema_database_is_migrated_and_archived(self):
        # 模拟快照里的旧库（range_instances 无 deadline 列，含进行中的实例）。
        runtime = self.test_root / "legacy-db"
        runtime.mkdir(parents=True)
        flags = {point: "flag{" + secrets.token_hex(16) + "}" for point in POINTS}
        (runtime / "runtime").mkdir(parents=True)
        (runtime / "runtime" / "legacy-runtime-key-1.json").write_text(
            json.dumps(flags), encoding="utf-8")
        conn = sqlite3.connect(runtime / "platform.sqlite3")
        old_schema = SCHEMA.replace("    deadline TEXT,\n", "")
        conn.executescript(old_schema)
        conn.execute("INSERT INTO users(username,password_hash,role,team_name)"
                     " VALUES(?,?,'admin',NULL),(?,?,'team','一号队')",
                     ("admin", generate_password_hash("admin123"),
                      "team1", generate_password_hash("team123")))
        conn.execute("INSERT INTO ranges(id,code,title,description,vuln_types,status)"
                     " VALUES(1,'range1_jd_shop','类京东购物平台','desc','', 'available')")
        conn.execute("INSERT INTO range_instances(id,range_id,published_by,status,runtime_key)"
                     " VALUES(7,1,1,'running','legacy-runtime-key-1')")
        conn.commit()
        conn.close()

        app = create_app({"TESTING": True, "INSTANCE_PATH": str(runtime)})
        with app.app_context():
            db = get_db()
            columns = {row[1] for row in db.execute("PRAGMA table_info(range_instances)")}
            self.assertIn("deadline", columns)
            self.assertIn("archived_at", columns)
            row = db.execute("SELECT id, status, deadline, archived_at FROM range_instances"
                             " WHERE id=7").fetchone()
            # 启动即清空对战现场：旧实例被关闭、归档并结算一次，deadline 仍为 NULL。
            self.assertEqual((row["id"], row["status"], row["deadline"]), (7, "closed", None))
            self.assertIsNotNone(row["archived_at"])
            self.assertEqual(db.execute("SELECT count(*) FROM instance_settlements"
                                        " WHERE instance_id=7").fetchone()[0], 1)
            from werkzeug.exceptions import HTTPException

            with self.assertRaises(HTTPException):
                read_flag(7, "weakpwd")
            self.assertEqual(settle_expired_instances(), 0)
        client = app.test_client()
        page = client.get("/admin/login")
        token = [line.split('value="')[1].split('"')[0] for line in
                 page.get_data(as_text=True).splitlines() if 'name="csrf_token"' in line][0]
        client.post("/admin/login", data={"username": "admin", "password": "admin123",
                                          "csrf_token": token})
        html = client.get("/admin").get_data(as_text=True)
        self.assertIn("已归档", html)
        self.assertIn("查看结算", html)


if __name__ == "__main__":
    unittest.main()
