import tempfile
import unittest
from pathlib import Path

from app import create_app
from db import get_db, judge_submission, publish_instance, read_flag


class LiveRankingTests(unittest.TestCase):
    def setUp(self):
        state = Path(tempfile.mkdtemp(prefix="web-range-rankings-"))
        self.app = create_app({"TESTING": True, "INSTANCE_PATH": str(state)})
        self.client = self.app.test_client()

    def test_feed_reflects_score_and_penalty_in_both_views(self):
        with self.app.app_context():
            users = {row["username"]: row["id"] for row in
                     get_db().execute("SELECT username,id FROM users")}
            instance_id = publish_instance(1, users["admin"])
            flag = read_flag(instance_id, "upload")
            self.assertEqual(judge_submission(users["team2"], instance_id, flag), "SCORE_10")

        def check_views(first, second, score):
            for view in ("summary", "table"):
                with self.subTest(view=view, score=score):
                    response = self.client.get("/scoreboard/live", query_string={"view": view})
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.cache_control.no_store)
                    html = response.get_data(as_text=True)
                    self.assertLess(html.index(first), html.index(second))
                    self.assertIn(str(score), html)
                    self.assertNotIn(flag, html)
                    self.assertNotIn("<html", html.lower())

        check_views("二号队", "一号队", 10)
        with self.app.app_context():
            for _ in range(4):
                judge_submission(users["team2"], instance_id, "错误提交")
        check_views("一号队", "二号队", -40)

    def test_summary_shows_leaders_while_admin_and_public_show_all_teams(self):
        with self.app.app_context():
            db = get_db()
            for username, team_name in (("team3", "三号队"), ("team4", "四号队")):
                db.execute(
                    "INSERT INTO users(username,team_name,password_hash,role) "
                    "SELECT ?,?,password_hash,'team' FROM users WHERE username='team1'",
                    (username, team_name),
                )
            admin_id = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()[0]
        with self.client.session_transaction() as session:
            session["user_id"] = admin_id
        for path in ("/", "/admin", "/scoreboard", "/scoreboard/live?view=summary",
                     "/scoreboard/live?view=table"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                html = response.get_data(as_text=True)
                self.assertIn("三号队", html)
                if path in ("/", "/scoreboard/live?view=summary"):
                    self.assertNotIn("四号队", html)
                else:
                    self.assertIn("四号队", html)
                if "live?" not in path:
                    self.assertIn("scoreboard.js", html)
