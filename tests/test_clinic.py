"""靶场二（校医院预约平台）的验收测试。

覆盖：发布埋点、靶场编号归位、正常页面不泄露、两处越权（预约/报告）、前端密钥泄露、
报告附件目录浏览泄露、预问诊回答质量、密钥按实例隔离、权限与关闭、删除清理。
"""

import json
import re
import sqlite3
import unittest
from pathlib import Path
from tempfile import mkdtemp

from app import create_app
from clinic_data import (CLINIC_POINTS, INTERNAL_REVIEW_NAME, ai_answer, appointment_id,
                         clinic_db_path, clinic_media_dir, open_clinic_db, report_id)
from db import RANGE_POINTS, close_instance, get_db, publish_instance, read_flag

CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
KEY_RE = re.compile(r'window\.CLINIC_AI_KEY = "([^"]+)"')
FLAG_RE = re.compile(r"flag\{[0-9a-f]{32}\}")


class ClinicRangeTests(unittest.TestCase):
    def setUp(self):
        self.runtime = Path(mkdtemp())
        self.app = create_app({"TESTING": True, "INSTANCE_PATH": str(self.runtime)})
        self.client = self.app.test_client()
        with self.app.app_context():
            range_id = get_db().execute(
                "SELECT id FROM ranges WHERE code='range2_clinic'").fetchone()["id"]
            self.range_id = range_id
            self.instance = publish_instance(range_id, 1, 30)
            self.flags = {point: read_flag(self.instance, point) for point in CLINIC_POINTS}

    # ---------- 辅助 ----------
    def login(self, client, path, username, password):
        page = client.get(path)
        token = CSRF_RE.search(page.get_data(as_text=True)).group(1)
        return client.post(path, data={"username": username, "password": password,
                                       "csrf_token": token})

    def login_admin(self, client=None):
        return self.login(client or self.client, "/admin/login", "admin", "admin123")

    def login_team(self, username="team1", password="team123", client=None):
        return self.login(client or self.client, "/team/login", username, password)

    def csrf(self, path):
        return CSRF_RE.search(self.client.get(path).get_data(as_text=True)).group(1)

    def clinic_page(self, path, instance=None):
        instance = self.instance if instance is None else instance
        joiner = "&" if "?" in path else "?"
        return self.client.get("%s%sinstance_id=%d" % (path, joiner, instance))

    def api_key(self, instance=None):
        instance = self.instance if instance is None else instance
        self.login_team()
        page = self.clinic_page("/clinic/ai/config.js", instance)
        self.assertEqual(page.status_code, 200)
        return KEY_RE.search(page.get_data(as_text=True)).group(1)

    def provider_get(self, path, key=None):
        headers = {} if key is None else {"Authorization": "Bearer " + key}
        return self.client.get(path, headers=headers)

    def provider_post(self, path, key, payload):
        headers = {"Authorization": "Bearer " + key}
        return self.client.post(path, json=payload, headers=headers)

    def account_rows(self, instance):
        conn = open_clinic_db(self.runtime, instance)
        try:
            return conn.execute("SELECT * FROM clinic_ai_accounts WHERE instance_id=?",
                                (instance,)).fetchone()
        finally:
            conn.close()

    def all_text(self, response):
        return response.get_data(as_text=True)

    # ---------- 1. 发布与入口 ----------
    def test_publish_creates_four_flags_and_clinic_workspace(self):
        with self.app.app_context():
            rows = get_db().execute(
                "SELECT vuln_point FROM flags WHERE instance_id=?", (self.instance,)).fetchall()
            self.assertEqual({row["vuln_point"] for row in rows}, set(CLINIC_POINTS))
            self.assertEqual(len(read_flag(self.instance, "ai_key_leak")), len("flag{") + 33)
        runtime_files = list((self.runtime / "runtime").glob("*.json"))
        self.assertEqual(len(runtime_files), 1)
        document = json.loads(runtime_files[0].read_text(encoding="utf-8"))
        self.assertEqual(set(document), set(CLINIC_POINTS))
        self.assertTrue(clinic_db_path(self.runtime, self.instance).exists())
        # 商城库没有为这个实例创建。
        self.assertFalse((self.runtime / "shop" / ("%d.sqlite3" % self.instance)).exists())
        # 管理员发布管理里能看到靶场二，并指向 /clinic/ 预览。
        self.login_admin()
        dashboard = self.all_text(self.client.get("/admin"))
        self.assertIn("校医院预约平台", dashboard)
        self.assertIn("/clinic/?instance_id=%d" % self.instance, dashboard)

    # ---------- 2. 正常页面不泄露 ----------
    def test_normal_pages_have_no_flag_and_ai_page_hides_credits(self):
        self.login_team()
        pages = ("/clinic/", "/clinic/appointments", "/clinic/reports",
                 "/clinic/ai", "/clinic/help")
        for path in pages:
            response = self.clinic_page(path)
            self.assertEqual(response.status_code, 200, path)
            text = self.all_text(response)
            for point, value in self.flags.items():
                self.assertNotIn(value, text, "%s 泄露了 %s" % (path, point))
        ai_page = self.all_text(self.clinic_page("/clinic/ai")).lower()
        self.assertNotIn("credits", ai_page)
        self.assertNotIn("额度", ai_page)
        self.assertNotIn("剩余", ai_page)
        self.assertNotIn("余额", ai_page)

    # ---------- 3. 预约越权（读 + 改） ----------
    def test_appointment_ownership_is_not_checked(self):
        self.login_team()
        own = appointment_id(self.instance, 1)   # 本队本人：江晚
        other = appointment_id(self.instance, 4)  # 虚构同学：周岚（医生内部备注里有 Flag）
        listing = self.all_text(self.clinic_page("/clinic/appointments"))
        self.assertIn(str(own), listing)
        self.assertNotIn(str(other), listing)
        response = self.clinic_page("/clinic/appointments/%d" % other)
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.flags["appointment_tamper"], self.all_text(response))
        edit_page = self.all_text(self.clinic_page("/clinic/appointments/%d/edit" % other))
        self.assertIn(self.flags["appointment_tamper"], edit_page)
        # 修改别人的预约也会成功。
        token = self.csrf("/clinic/appointments/%d/edit" % other)
        response = self.client.post(
            "/clinic/appointments/%d/edit?instance_id=%d" % (other, self.instance),
            data={"csrf_token": token, "instance_id": self.instance,
                  "department": "口腔科", "scheduled_at": "2026-12-09 10:30",
                  "chief_complaint": "改约测试"})
        self.assertEqual(response.status_code, 302)
        detail = self.all_text(self.clinic_page("/clinic/appointments/%d" % other))
        self.assertIn("口腔科", detail)
        self.assertIn("改约测试", detail)
        self.assertIn(self.flags["appointment_tamper"], detail)

    # ---------- 4. 报告越权 ----------
    def test_report_ownership_is_not_checked(self):
        self.login_team()
        own = report_id(self.instance, 1)
        other = report_id(self.instance, 3)  # 林一的报告，复核意见里有 Flag
        listing = self.all_text(self.clinic_page("/clinic/reports"))
        self.assertIn(str(own), listing)
        self.assertNotIn(str(other), listing)
        own_page = self.all_text(self.clinic_page("/clinic/reports/%d" % own))
        self.assertNotIn(self.flags["report_idor"], own_page)
        other_page = self.clinic_page("/clinic/reports/%d" % other)
        self.assertEqual(other_page.status_code, 200)
        self.assertIn(self.flags["report_idor"], self.all_text(other_page))

    # ---------- 5. 前端密钥泄露 ----------
    def test_ai_key_is_leaked_in_frontend_script(self):
        self.login_team()
        response = self.clinic_page("/clinic/ai/config.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("javascript", response.headers["Content-Type"])
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        key = KEY_RE.search(self.all_text(response)).group(1)
        self.assertEqual(key, self.account_rows(self.instance)["api_key"])
        self.assertNotIn(key, self.all_text(self.clinic_page("/clinic/ai")))

    # ---------- 6. 网关账户泄露 ----------
    def test_provider_leaks_audit_note_by_bearer_key(self):
        key = self.api_key()
        account = self.provider_get("/ai-provider/v1/account", key)
        self.assertEqual(account.status_code, 200)
        payload = account.get_json()
        self.assertEqual(payload["audit_note"], self.flags["ai_key_leak"])
        self.assertEqual(payload["instance_id"], self.instance)
        self.assertEqual(self.provider_get("/ai-provider/v1/account").status_code, 401)
        self.assertEqual(self.provider_get("/ai-provider/v1/account",
                                           "clinic_sk_%d_%s" % (self.instance, "0" * 32)).status_code, 401)

    def test_provider_chat_records_usage_and_returns_answer(self):
        key = self.api_key()
        before = self.account_rows(self.instance)["credits_used"]
        response = self.provider_post(
            "/ai-provider/v1/chat/completions", key,
            {"model": "clinic-triage-1",
             "messages": [{"role": "user", "content": "发热两天怎么办"}]})
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["choices"][0]["message"]["content"],
                         ai_answer("发热两天怎么办")["answer"])
        self.assertEqual(self.account_rows(self.instance)["credits_used"], before + 1)

    # ---------- 7. 密钥按实例隔离 ----------
    def test_keys_are_isolated_between_instances(self):
        with self.app.app_context():
            second = publish_instance(self.range_id, 1, 30)
            second_flags = {point: read_flag(second, point) for point in CLINIC_POINTS}
        key_first = self.account_rows(self.instance)["api_key"]
        key_second = self.account_rows(second)["api_key"]
        first_account = self.provider_get("/ai-provider/v1/account", key_first).get_json()
        second_account = self.provider_get("/ai-provider/v1/account", key_second).get_json()
        self.assertEqual(first_account["instance_id"], self.instance)
        self.assertEqual(second_account["instance_id"], second)
        self.assertEqual(first_account["audit_note"], self.flags["ai_key_leak"])
        self.assertEqual(second_account["audit_note"], second_flags["ai_key_leak"])
        # A 的密钥查不到 B 的账户；交换密钥只拿到各自的备注。
        swapped = self.provider_get("/ai-provider/v1/account", key_second).get_json()
        self.assertNotIn(self.flags["ai_key_leak"], json.dumps(swapped))

    # ---------- 8. 预问诊回答质量 ----------
    def test_ai_assistant_gives_structured_answers(self):
        febrile = ai_answer("发热两天，最高 38.2℃")
        self.assertTrue(febrile["matched"])
        self.assertEqual(febrile["department"], "全科门诊")
        self.assertIn("38.5", febrile["answer"])
        self.assertTrue(febrile["followups"])
        dental = ai_answer("牙疼三天，遇冷更明显")
        self.assertEqual(dental["department"], "口腔科")
        self.assertIn("口腔科", dental["answer"])
        mental = ai_answer("最近失眠，白天注意力下降")
        self.assertEqual(mental["department"], "心理咨询")
        service = ai_answer("怎么预约口腔科")
        self.assertTrue(service["matched"])
        urgent = ai_answer("胸痛，喘不上气")
        self.assertTrue(urgent["urgent"])
        self.assertIn("急诊", urgent["department"])
        fallback = ai_answer("随便问问今天天气")
        self.assertFalse(fallback["matched"])
        self.assertIn("补充", fallback["answer"])
        # 页面把答案分段渲染，并给出建议科室与追问入口。
        self.login_team()
        response = self.client.get(
            "/clinic/ai",
            query_string={"instance_id": self.instance, "q": "发热两天，最高 38.2℃"})
        self.assertEqual(response.status_code, 200)
        page = self.all_text(response)
        self.assertIn("建议科室", page)
        self.assertIn("全科门诊", page)
        self.assertIn("继续追问", page)
        chips = self.all_text(self.clinic_page("/clinic/ai"))
        self.assertIn("发热两天，最高 38.2℃", chips)

    # ---------- 9. 报告附件目录浏览泄露 ----------
    def test_report_attachment_directory_is_browsable(self):
        self.login_team()
        own_report = report_id(self.instance, 1)
        default = self.all_text(self.clinic_page("/clinic/reports/%d/attachment" % own_report))
        self.assertIn("report-sample.txt", default)
        self.assertNotIn(self.flags["report_file_leak"], default)
        parent = self.all_text(
            self.clinic_page("/clinic/reports/%d/attachment?name=.." % own_report))
        self.assertIn("internal", parent)
        internal = self.all_text(
            self.clinic_page("/clinic/reports/%d/attachment?name=../internal" % own_report))
        self.assertIn(INTERNAL_REVIEW_NAME, internal)
        leak = self.clinic_page(
            "/clinic/reports/%d/attachment?name=../internal/%s"
            % (own_report, INTERNAL_REVIEW_NAME))
        self.assertEqual(leak.status_code, 200)
        self.assertIn(self.flags["report_file_leak"], self.all_text(leak))
        outside = self.clinic_page(
            "/clinic/reports/%d/attachment?name=../../../../runtime" % own_report)
        self.assertEqual(outside.status_code, 404)

    # ---------- 8. 权限、关闭与预览 ----------
    def test_permissions_closing_and_admin_preview(self):
        anonymous = self.app.test_client()
        response = anonymous.get("/clinic/?instance_id=%d" % self.instance)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/team/login", response.headers["Location"])
        self.login_admin()
        preview = self.clinic_page("/clinic/")
        self.assertEqual(preview.status_code, 200)
        self.assertIn("管理员只读预览", self.all_text(preview))
        self.assertEqual(self.clinic_page("/clinic/appointments").status_code, 403)
        self.assertEqual(self.clinic_page("/clinic/ai/ask").status_code, 405)
        team_client = self.app.test_client()
        self.login_team("team2", "team123", client=team_client)
        self.assertEqual(team_client.get("/clinic/?instance_id=%d" % self.instance).status_code, 200)
        with self.app.app_context():
            close_instance(self.instance)
        self.assertEqual(self.clinic_page("/clinic/").status_code, 410)

    # ---------- 9. 删除实例清理业务库 ----------
    def test_delete_instance_removes_clinic_database(self):
        path = clinic_db_path(self.runtime, self.instance)
        self.assertTrue(path.exists())
        self.login_admin()
        token = self.csrf("/admin")
        response = self.client.post(
            "/admin/instance/%d/delete" % self.instance,
            data={"csrf_token": token})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(path.exists())
        with self.app.app_context():
            self.assertIsNone(get_db().execute(
                "SELECT 1 FROM range_instances WHERE id=?", (self.instance,)).fetchone())
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM flags").fetchone()[0], 0)
        self.assertFalse((self.runtime / "clinic_media" / str(self.instance)).exists())

    # ---------- 10. 平台层契约 ----------
    def test_platform_contract_for_second_range(self):
        self.assertEqual(RANGE_POINTS["range2_clinic"], CLINIC_POINTS)
        self.assertEqual(len(CLINIC_POINTS), 4)
        with self.app.app_context():
            row = get_db().execute(
                "SELECT r.code, i.status FROM range_instances i JOIN ranges r ON r.id=i.range_id"
                " WHERE i.id=?", (self.instance,)).fetchone()
            self.assertEqual(row["code"], "range2_clinic")
            self.assertEqual(row["status"], "running")
        # 判分链路不区分靶场：提交本实例的 Flag 照样 +10。
        self.login_team()
        token = self.csrf("/team/submit?instance_id=%d" % self.instance)
        response = self.client.post(
            "/team/submit",
            data={"csrf_token": token, "instance_id": self.instance,
                  "flag": self.flags["ai_key_leak"], "action": "submit"},
            follow_redirects=True)
        self.assertIn("提交正确", self.all_text(response))
        self.assertIn("/clinic/?instance_id=%d" % self.instance, self.all_text(response))
        with self.app.app_context():
            self.assertEqual(get_db().execute(
                "SELECT COUNT(*) FROM submissions WHERE instance_id=? AND correct=1"
                " AND scored=1", (self.instance,)).fetchone()[0], 1)


    # ---------- 11. 旧库迁移 ----------
    def test_migrates_old_flags_check_with_view(self):
        runtime = Path(mkdtemp())
        conn = sqlite3.connect(runtime / "platform.sqlite3")
        conn.executescript("""
            CREATE TABLE users (
                id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL,
                role TEXT NOT NULL, team_name TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE ranges (
                id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, title TEXT NOT NULL,
                description TEXT NOT NULL, vuln_types TEXT NOT NULL, status TEXT NOT NULL);
            CREATE TABLE range_instances (
                id INTEGER PRIMARY KEY, range_id INTEGER NOT NULL REFERENCES ranges(id),
                published_by INTEGER NOT NULL REFERENCES users(id), runtime_key TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                closed_at TEXT, settled_at TEXT);
            CREATE TABLE flags (
                id INTEGER PRIMARY KEY, instance_id INTEGER NOT NULL REFERENCES range_instances(id),
                vuln_point TEXT NOT NULL CHECK (vuln_point IN ('weakpwd','sqli','upload','idor')),
                flag_hash TEXT NOT NULL UNIQUE, score INTEGER NOT NULL DEFAULT 10 CHECK (score = 10),
                UNIQUE (instance_id, vuln_point), UNIQUE (id, instance_id));
            CREATE TABLE submissions (
                id INTEGER PRIMARY KEY, team_id INTEGER NOT NULL REFERENCES users(id),
                instance_id INTEGER NOT NULL REFERENCES range_instances(id),
                flag_id INTEGER REFERENCES flags(id), submitted_hash TEXT NOT NULL,
                correct INTEGER NOT NULL CHECK (correct IN (0,1)),
                scored INTEGER NOT NULL CHECK (scored IN (0,1) AND scored <= correct),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CHECK ((flag_id IS NULL AND correct = 0) OR (flag_id IS NOT NULL AND correct = 1)));
            CREATE TABLE penalties (
                id INTEGER PRIMARY KEY, team_id INTEGER NOT NULL REFERENCES users(id),
                instance_id INTEGER NOT NULL REFERENCES range_instances(id),
                amount INTEGER NOT NULL DEFAULT -50 CHECK (amount = -50), reason TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (team_id, instance_id));
            CREATE VIEW v_scores AS SELECT id AS team_id, 0 AS score FROM users;
        """)
        conn.commit()
        conn.close()
        app = create_app({"TESTING": True, "INSTANCE_PATH": str(runtime)})
        with app.app_context():
            sql = get_db().execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='flags'").fetchone()["sql"]
            self.assertIn("report_idor", sql)
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM v_scores").fetchone()[0], 2)


    # ---------- 12. 校医院占用预留的靶场二号位 ----------
    def test_clinic_takes_over_reserved_slot_two(self):
        runtime = Path(mkdtemp())
        create_app({"TESTING": True, "INSTANCE_PATH": str(runtime)})
        conn = sqlite3.connect(str(runtime / "platform.sqlite3"))
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("UPDATE ranges SET id=4 WHERE code='range2_clinic'")
            conn.execute(
                "INSERT OR REPLACE INTO ranges(id, code, title, description, vuln_types, status)"
                " VALUES(2, 'range2_placeholder', '靶场二号', '预留靶场', '', 'disabled')")
            conn.execute(
                "INSERT INTO range_instances(id, range_id, published_by, runtime_key, status,"
                " published_at) VALUES(1, 4, 1, 'legacy-runtime-key', 'closed',"
                " '2026-12-01 10:00:00')")
            conn.commit()
        finally:
            conn.close()
        app = create_app({"TESTING": True, "INSTANCE_PATH": str(runtime)})
        with app.app_context():
            slots = {row["code"]: row["id"] for row in get_db().execute(
                "SELECT id, code FROM ranges ORDER BY id")}
            self.assertEqual(slots["range1_jd_shop"], 1)
            self.assertEqual(slots["range2_clinic"], 2)
            self.assertEqual(slots["range3_placeholder"], 3)
            self.assertNotIn("range2_placeholder", slots)
            self.assertEqual(get_db().execute(
                "SELECT range_id FROM range_instances WHERE id=1").fetchone()[0], 2)
        admin = app.test_client()
        login_page = self.all_text(admin.get("/admin/login"))
        token = CSRF_RE.search(login_page).group(1)
        admin.post("/admin/login", data={"csrf_token": token, "username": "admin",
                                         "password": "admin123"})
        publish = self.all_text(admin.get("/admin/publish"))
        self.assertLess(publish.index("校医院"), publish.index("靶场三号"))


if __name__ == "__main__":
    unittest.main()
