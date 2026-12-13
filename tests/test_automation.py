import os
from pathlib import Path
import tempfile
import unittest

# Configure isolated test DB and disable background thread before importing app
_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["TRENDORA_ENABLE_WORKER"] = "false"
os.environ["TRENDORA_SECRET_KEY"] = "test-secret-key-for-unit-tests-only-12345"

import config
import database

config.DB_PATH = Path(_TMP_DIR.name) / "test_trendora.db"
database.DB_PATH = config.DB_PATH

import app as trendora_app
from services.meta_service import encrypt_token, decrypt_token
from services.scheduler_service import process_due_posts


class TrendoraAutomationTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database.init_db()
        cls.client = trendora_app.app.test_client()

    @classmethod
    def tearDownClass(cls):
        _TMP_DIR.cleanup()

    def _get_csrf(self):
        res = self.client.get("/api/auth/session")
        self.assertEqual(res.status_code, 200)
        return res.get_json()["csrf_token"]

    def _headers(self, csrf):
        return {"X-CSRF-Token": csrf, "Content-Type": "application/json"}

    def test_01_auth_csrf_and_encryption(self):
        # Token encryption round-trip
        enc = encrypt_token("EAAG_SAMPLE_META_TOKEN")
        self.assertNotEqual(enc, "EAAG_SAMPLE_META_TOKEN")
        self.assertEqual(decrypt_token(enc), "EAAG_SAMPLE_META_TOKEN")

        # Unauthenticated root redirects to dedicated /login page; API rejects with 401
        r_root = self.client.get("/")
        self.assertEqual(r_root.status_code, 302)
        self.assertIn("/login", r_root.headers.get("Location", ""))
        r_login_page = self.client.get("/login")
        self.assertEqual(r_login_page.status_code, 200)
        self.assertNotIn(b"&#34;", r_login_page.data)
        self.assertIn(b'let mode = "register"', r_login_page.data)

        r_unauth = self.client.get("/api/automation/overview")
        self.assertEqual(r_unauth.status_code, 401)

        # Missing CSRF rejection
        r_no_csrf = self.client.post("/api/auth/register", json={"username": "admin1", "email": "a@b.com", "password": "Password123!"})
        self.assertEqual(r_no_csrf.status_code, 403)

        # Register first admin user (Sign Up)
        csrf = self._get_csrf()
        r_reg = self.client.post(
            "/api/auth/register",
            headers=self._headers(csrf),
            json={"username": "creator1", "email": "creator@trendora.local", "password": "Password123!"},
        )
        self.assertEqual(r_reg.status_code, 200)
        self.csrf = r_reg.get_json()["csrf_token"]

        # Logout & Sign Up a second creator user (two-option Login & Sign Up)
        self.client.post("/api/auth/logout", headers=self._headers(self.csrf))
        csrf_signup2 = self._get_csrf()
        r_reg2 = self.client.post(
            "/api/auth/register",
            headers=self._headers(csrf_signup2),
            json={"username": "creator2", "email": "creator2@trendora.local", "password": "Password123!"},
        )
        self.assertEqual(r_reg2.status_code, 200)
        self.assertEqual(r_reg2.get_json()["user"]["role"], "creator")

        # Logout & Login as first user
        self.client.post("/api/auth/logout", headers=self._headers(r_reg2.get_json()["csrf_token"]))
        csrf2 = self._get_csrf()
        r_login = self.client.post(
            "/api/auth/login",
            headers=self._headers(csrf2),
            json={"identifier": "creator1", "password": "Password123!"},
        )
        self.assertEqual(r_login.status_code, 200)

        # Env-backed creator account seeding & login
        os.environ["TRENDORA_ADMIN_USERNAME"] = "env_creator"
        os.environ["TRENDORA_ADMIN_EMAIL"] = "env@trendora.local"
        os.environ["TRENDORA_ADMIN_PASSWORD"] = "EnvPass123!"
        seeded = trendora_app.ensure_env_creator_account()
        self.assertIsNotNone(seeded)
        self.assertEqual(seeded["username"], "env_creator")
        self.client.post("/api/auth/logout", headers=self._headers(r_login.get_json()["csrf_token"]))
        csrf3 = self._get_csrf()
        r_env_login = self.client.post(
            "/api/auth/login",
            headers=self._headers(csrf3),
            json={"identifier": "env_creator", "password": "EnvPass123!"},
        )
        self.assertEqual(r_env_login.status_code, 200)
        self.client.post("/api/auth/logout", headers=self._headers(r_env_login.get_json()["csrf_token"]))

    def test_02_full_workflow_retry_pause_and_clicks(self):
        csrf = self._get_csrf()
        # Ensure logged in
        sess = self.client.get("/api/auth/session").get_json()
        if not sess["authenticated"]:
            r_login = self.client.post(
                "/api/auth/login",
                headers=self._headers(csrf),
                json={"identifier": "creator1", "password": "Password123!"},
            )
            csrf = r_login.get_json()["csrf_token"]

        # 1. Verify /api/automation/overview works cleanly without social connect routes
        r_ov = self.client.get("/api/automation/overview")
        self.assertEqual(r_ov.status_code, 200)
        self.assertIn("settings", r_ov.get_json())

        # 3. Import authorized product feed (1 valid, 1 non-compliant)
        r_imp = self.client.post(
            "/api/products/import",
            headers=self._headers(csrf),
            json={
                "items": [
                    {
                        "name": "Ergonomic Laptop Stand",
                        "category": "Student Essentials",
                        "price": 1299,
                        "external_asin": "B0TESTSTAND1",
                        "affiliate_url": "https://www.amazon.in/dp/B0TESTSTAND1?tag=trendora-21",
                        "image_url": "https://images.unsplash.com/photo-1527864550417-7fd91fc51a46?w=900",
                        "image_permission_status": "approved",
                        "availability_status": "available",
                        "description": "Aluminum foldable stand designed for comfortable desk posture.",
                    },
                    {
                        "name": "Bad Unverified Item",
                        "category": "General",
                        "affiliate_url": "https://example.com/not-amazon",
                        "image_permission_status": "unverified",
                        "description": "Short",
                    },
                ]
            },
        )
        self.assertEqual(r_imp.status_code, 200)
        pids = r_imp.get_json()["summary"]["product_ids"]
        valid_pid, invalid_pid = pids[0], pids[1]

        # Approving invalid product must fail compliance
        r_bad_app = self.client.post(f"/api/products/{invalid_pid}/approval", headers=self._headers(csrf), json={"approval_status": "approved"})
        self.assertEqual(r_bad_app.status_code, 400)

        # Approving valid product must succeed
        r_good_app = self.client.post(f"/api/products/{valid_pid}/approval", headers=self._headers(csrf), json={"approval_status": "approved"})
        self.assertEqual(r_good_app.status_code, 200)

        # 4. Generate AI content & test quality validation pause
        r_gen = self.client.post(
            "/api/ai/content/generate",
            headers=self._headers(csrf),
            json={"product_id": valid_pid, "platform": "instagram", "tone": "informative", "auto_approve": True},
        )
        self.assertEqual(r_gen.status_code, 200)
        gc = r_gen.get_json()["items"][0]
        self.assertEqual(gc["validation_status"], "valid")
        self.assertIn("Amazon Associate", gc["caption"])

        # Removing disclosure pauses invalid content
        r_invalid_edit = self.client.put(
            f"/api/ai/content/{gc['id']}",
            headers=self._headers(csrf),
            json={"caption": "Buy this now 100% guaranteed!", "approval_status": "draft"},
        )
        self.assertEqual(r_invalid_edit.status_code, 200)
        self.assertEqual(r_invalid_edit.get_json()["item"]["validation_status"], "paused_invalid")

        # Restore valid disclosure & approve
        r_restore = self.client.put(
            f"/api/ai/content/{gc['id']}",
            headers=self._headers(csrf),
            json={"caption": gc["caption"], "approval_status": "approved"},
        )
        self.assertEqual(r_restore.status_code, 200)
        self.assertEqual(r_restore.get_json()["item"]["approval_status"], "approved")

        # 5. Schedule into IST slot & test duplicate prevention
        r_sched = self.client.post(
            "/api/automation/schedules",
            headers=self._headers(csrf),
            json={"generated_content_id": gc["id"], "slot_date": "2026-12-14", "slot_time_ist": "09:00"},
        )
        self.assertEqual(r_sched.status_code, 200)
        sched_id = r_sched.get_json()["post"]["id"]

        r_dup = self.client.post(
            "/api/automation/schedules",
            headers=self._headers(csrf),
            json={"generated_content_id": gc["id"], "slot_date": "2026-12-14", "slot_time_ist": "12:00"},
        )
        self.assertEqual(r_dup.status_code, 400)

        # 6. Simulate IG success + FB failure -> partial -> retry ONLY FB
        r_fail_fb = self.client.post(
            f"/api/automation/schedules/{sched_id}/retry",
            headers=self._headers(csrf),
            json={"simulate_fb_fail": True},
        )
        self.assertEqual(r_fail_fb.status_code, 200)
        res1 = r_fail_fb.get_json()["result"]["results"][0]
        self.assertEqual(res1["ig_status"], "published")
        self.assertEqual(res1["fb_status"], "failed")
        self.assertEqual(res1["overall_status"], "partial")
        first_ig_id = res1["ig_media_id"]

        # Retry without error -> IG media ID unchanged (not duplicated), FB succeeds!
        r_retry_ok = self.client.post(
            f"/api/automation/schedules/{sched_id}/retry",
            headers=self._headers(csrf),
            json={},
        )
        self.assertEqual(r_retry_ok.status_code, 200)
        res2 = r_retry_ok.get_json()["result"]["results"][0]
        self.assertEqual(res2["ig_media_id"], first_ig_id)
        self.assertEqual(res2["fb_status"], "published")
        self.assertEqual(res2["overall_status"], "published")

        # 7. Automation Pause / Resume
        self.client.post("/api/automation/settings", headers=self._headers(csrf), json={"is_enabled": False})
        paused_res = process_due_posts()
        self.assertEqual(paused_res.get("skipped"), "automation_paused")

        self.client.post("/api/automation/settings", headers=self._headers(csrf), json={"is_enabled": True})
        resumed_res = process_due_posts()
        self.assertNotIn("skipped", resumed_res)

        # 8. Affiliate click tracking & analytics
        products = self.client.get("/api/products").get_json()
        short_code = next(p["short_code"] for p in products if p["id"] == valid_pid)
        r_go = self.client.get(f"/go/{short_code}")
        self.assertEqual(r_go.status_code, 302)

        analytics = self.client.get("/api/automation/analytics").get_json()
        self.assertGreaterEqual(analytics["overall"]["published"], 1)
        self.assertGreaterEqual(analytics["instagram"]["published"], 1)
        self.assertGreaterEqual(analytics["facebook"]["published"], 1)
        self.assertTrue(any(c["click_count"] >= 1 for c in analytics["product_clicks"]))

        # 10. Vercel Cron endpoint authorization
        os.environ["CRON_SECRET"] = "test-cron-secret"
        r_cron_unauth = self.client.get("/api/cron/process-due")
        self.assertEqual(r_cron_unauth.status_code, 401)
        r_cron_ok = self.client.get(
            "/api/cron/process-due",
            headers={"Authorization": "Bearer test-cron-secret"},
        )
        self.assertEqual(r_cron_ok.status_code, 200)

        # 8b. Public approved catalog only exposes approved products (never pending/unverified)
        r_pub = self.client.get("/api/public/catalog")
        self.assertEqual(r_pub.status_code, 200)
        pub_items = r_pub.get_json()
        self.assertEqual(len(pub_items), 1)
        self.assertEqual(pub_items[0]["id"], valid_pid)
        self.assertIn(f"/go/{short_code}", pub_items[0]["affiliate_url"])

        # 8c. DualRow & SQL translation helpers for Postgres compatibility
        row = database.DualRow({"id": 42, "name": "Stand"})
        self.assertEqual(row[0], 42)
        self.assertEqual(row["name"], "Stand")
        self.assertEqual(dict(row), {"id": 42, "name": "Stand"})
        self.assertEqual(list(row), [42, "Stand"])
        self.assertEqual(
            database._translate_qmarks_to_percent_s("SELECT * FROM products WHERE id=? AND name='?'"),
            "SELECT * FROM products WHERE id=%s AND name='?'",
        )
        self.assertIn("SERIAL PRIMARY KEY", database._translate_ddl_for_postgres("id INTEGER PRIMARY KEY AUTOINCREMENT"))

        # 9. Legacy endpoints still work
        r_leg = self.client.post(
            "/api/content/generate",
            headers=self._headers(csrf),
            json={"title": "Legacy Study Desk Guide", "platform": "Instagram", "content_type": "Post"},
        )
        self.assertEqual(r_leg.status_code, 200)
        r_csv = self.client.get("/export/approved.csv")
        self.assertEqual(r_csv.status_code, 200)


if __name__ == "__main__":
    unittest.main()
