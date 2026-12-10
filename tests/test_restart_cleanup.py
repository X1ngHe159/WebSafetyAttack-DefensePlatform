"""重启清空与管理端清理测试。运行方式同现有测试：
python -m unittest discover -s tests -v
全部使用独立临时比赛数据，不影响快照自带的 instance。"""

import json
import unittest
from pathlib import Path
from tempfile import mkdtemp

from app import create_app
from db import RANGE_POINTS, get_db, publish_instance, read_flag

POINTS = RANGE_POINTS["range1_jd_shop"]


class RestartCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test_root = Path(mkdtemp(prefix="web-range-restart-"))

    def setUp(self):
        self.runtime = self.test_root / self._testMethodName
        self.app = create_app({"TESTING": True, "INSTANCE_PATH": str(self.runtime)})

    def restart(self):
        self.app = create_app({"TESTING": True, "INSTANCE_PATH": str(self.runtime)})

    def query(self, sql, params=()):
        with self.app.app_context():
            return get_db().execute(sql, params).fetchall()

    def scalar(self, sql, params=()):
        return self.query(sql, params)[0][0]

    def publish(self, duration=None):
        with self.app.app_context():
            admin_id = get_db().execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
            kwargs = {} if duration is None else {"duration_minutes": duration}
            return publish_instance(1, admin_id, **kwargs)

    def flags(self, instance_id):
        with self.app.app_context():
            return {point: read_flag(instance_id, point) for point in POINTS}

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
        token = None
        for line in client.get(url).get_data(as_text=True).splitlines():
            if 'name="csrf_token"' in line:
                token = line.split('value="')[1].split('"')[0]
                break
        self.assertTrue(token, f"{url} 缺少表单令牌")
        return token

    def submit(self, client, instance_id, flag):
        token = self.csrf(client, "/team/submit")
        return client.post("/team/submit",
                           data={"instance_id": instance_id, "flag": flag, "csrf_token": token},
                           follow_redirects=True)

    def test_restart_archives_every_instance_and_keeps_records_for_admin(self):
        first = self.publish(15)
        second = self.publish(60)
        first_flags = self.flags(first)
        team = self.login("team1")
        self.assertIn("提交正确", self.submit(team, first, first_flags["idor"]).get_data(as_text=True))
        runtime_key = self.query("SELECT runtime_key FROM range_instances WHERE id=?", (first,))[0][0]
        runtime_file = self.runtime / "runtime" / f"{runtime_key}.json"
        self.assertTrue(runtime_file.exists())

        self.restart()

        rows = self.query("SELECT id, status, archived_at FROM range_instances ORDER BY id")
        self.assertEqual([row["id"] for row in rows], [first, second])
        for row in rows:
            self.assertEqual(row["status"], "closed")
            self.assertIsNotNone(row["archived_at"], f"实例 {row['id']} 重启后没有归档")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM instance_settlements"), 2)
        self.assertEqual(self.scalar("SELECT COALESCE(SUM(score),0) FROM v_scores"), 0)
        self.assertEqual(self.scalar("SELECT COALESCE(SUM(solved),0) FROM v_scores"), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM submissions"), 1)
        self.assertTrue(runtime_file.exists(), "归档阶段不应删除运行时文件")

        admin = self.login("admin")
        page = admin.get("/admin").get_data(as_text=True)
        self.assertIn("已归档", page)
        self.assertIn("查看结算", page)
        self.assertIn("删除实例", page)
        self.assertIn("清空历史实例", page)

        team = self.login("team1")
        team_page = team.get("/team").get_data(as_text=True)
        self.assertNotIn("进入实例", team_page)
        self.assertEqual(team.get(f"/range1/?instance_id={first}").status_code, 410)
        submit_page = team.get("/team/submit").get_data(as_text=True)
        self.assertNotIn(f'value="{first}"', submit_page)

    def test_admin_can_delete_one_instance_and_clear_all_history(self):
        first = self.publish(15)
        second = self.publish(15)
        self.restart()
        media = self.runtime / "shop_media" / str(first)
        uploads = self.runtime / "uploads" / str(first)
        shop_file = self.runtime / "shop" / f"{first}.sqlite3"
        self.assertTrue(media.is_dir())
        self.assertTrue(shop_file.exists(), "实例应有独立的商城数据库")
        runtime_key = self.query("SELECT runtime_key FROM range_instances WHERE id=?", (first,))[0][0]
        runtime_file = self.runtime / "runtime" / f"{runtime_key}.json"
        self.assertTrue(runtime_file.exists())
        settlement_rows_before = self.scalar("SELECT COUNT(*) FROM settlement_rows")

        admin = self.login("admin")
        token = self.csrf(admin, "/admin")
        response = admin.post(f"/admin/instance/{first}/delete",
                              data={"csrf_token": token}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"实例 #{first}", response.get_data(as_text=True))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM range_instances WHERE id=?", (first,)), 0)
        for table in ("flags", "submissions", "penalties", "instance_settlements"):
            self.assertEqual(
                self.scalar(f"SELECT COUNT(*) FROM {table} WHERE instance_id=?", (first,)), 0,
                f"{table} 仍留有实例 {first} 的记录")
        self.assertFalse(shop_file.exists(), "删除实例后商城数据库仍在")
        self.assertLess(self.scalar("SELECT COUNT(*) FROM settlement_rows"), settlement_rows_before)
        self.assertFalse(runtime_file.exists(), "删除实例后运行时文件仍在")
        self.assertFalse(media.exists(), "删除实例后店铺数据目录仍在")
        self.assertFalse(uploads.exists(), "删除实例后上传目录仍在")

        token = self.csrf(admin, "/admin")
        response = admin.post("/admin/instances/clear-archived", data={"csrf_token": token},
                              follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM range_instances"), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM instance_settlements"), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM ranges"), 3, "靶场定义不能被删除")
        self.assertIn("清空", (admin.get("/admin").get_data(as_text=True)))

        team = self.login("team2")
        self.assertEqual(team.get("/team").status_code, 200)
        self.assertEqual(team.get("/scoreboard").status_code, 200)


if __name__ == "__main__":
    unittest.main()
