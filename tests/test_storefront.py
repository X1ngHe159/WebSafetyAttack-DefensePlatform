import re
import unittest
from pathlib import Path
from tempfile import mkdtemp

from app import create_app
from db import get_db, publish_instance

FLAG = re.compile(r"flag\{[0-9a-f]{32}\}")


class StorefrontAccessTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({"TESTING": True, "INSTANCE_PATH": str(Path(mkdtemp(prefix="rangelab-shop-")))})
        with self.app.app_context():
            admin_id = get_db().execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
            self.instance_id = publish_instance(1, admin_id)
        self.url = f"/range1/?instance_id={self.instance_id}"
        self.product = f"/range1/product/1?instance_id={self.instance_id}"
        self.admin = self.app.test_client()
        login = self.admin.get("/admin/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', login)[1]
        self.admin.post("/admin/login", data={"username": "admin", "password": "admin123", "csrf_token": token})

    def test_preview_catalog_and_product_are_separate_from_admin(self):
        self.assertIn("预览靶场", self.admin.get("/admin").get_data(as_text=True))
        for url in (self.url, self.product):
            response = self.admin.get(url)
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)
            self.assertIn("shop.css", html)
            self.assertNotIn("platform.css", html)
            self.assertNotIn('name="body"', html)
            self.assertNotRegex(html, FLAG)
        self.assertIn("横线笔记本", self.admin.get(self.url + "&q=横线笔记本").get_data(as_text=True))
        desktop = self.admin.get(self.url + "&category=桌面").get_data(as_text=True)
        self.assertIn("铝合金桌面支架", desktop)
        self.assertNotIn("便携理线带", desktop)
        self.assertIn(self.app.test_client().get(self.url).status_code, (302, 303))

    def test_admin_preview_cannot_submit_or_enter_team_activities(self):
        dashboard = self.admin.get("/admin").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', dashboard)[1]
        comment = f"/range1/product/1/comment?instance_id={self.instance_id}"
        self.assertEqual(self.admin.post(comment, data={"csrf_token": token, "body": "test"}).status_code, 403)
        for path in ("/range1/merchant", "/range1/merchant/console", "/range1/search-review/legacy?q=%E7%81%AF",
                     "/range1/notices", "/range1/upload", "/range1/orders", f"/range1/order/{1014}"):
            separator = "&" if "?" in path else "?"
            url = f"{path}{separator}instance_id={self.instance_id}"
            response = self.admin.get(url)
            self.assertEqual(response.status_code, 403, url)
            self.assertNotRegex(response.get_data(as_text=True), FLAG)
        from range_data import open_shop_db
        conn = open_shop_db(self.app.config["INSTANCE_PATH"], self.instance_id)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM shop_comments").fetchone()[0], 0)
        finally:
            conn.close()
        body = self.admin.post(f"/admin/instance/{self.instance_id}/close",
                               data={"csrf_token": token}, follow_redirects=True)
        self.assertEqual(body.status_code, 200)
        self.assertEqual(self.admin.get(self.url).status_code, 410)


if __name__ == "__main__":
    unittest.main()
