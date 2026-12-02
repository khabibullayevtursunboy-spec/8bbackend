from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from .views import _scrub, SYNC_SECTIONS

User = get_user_model()


class SyncSecurityTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="student", password="secret123", role="student")
        self.teacher = User.objects.create_user(username="teacher", password="secret123", role="teacher")

    def test_sync_update_allows_cross_device_sync(self):
        # Cross-device sync uchun unauthenticated ham yoza oladi (scrub + allowlist + protected saqlanadi)
        resp = self.client.post("/api/data/update", {"section": "settings", "data": {}}, format="json")
        self.assertEqual(resp.status_code, 200)

    def test_invalid_section_rejected(self):
        self.client.force_authenticate(self.user)
        resp = self.client.post("/api/data/update", {"section": "__proto__", "data": {}}, format="json")
        self.assertEqual(resp.status_code, 400)

    def test_unknown_section_rejected(self):
        self.client.force_authenticate(self.user)
        resp = self.client.post("/api/data/update", {"section": "nope", "data": []}, format="json")
        self.assertEqual(resp.status_code, 400)

    def test_protected_section_requires_teacher_or_admin(self):
        self.client.force_authenticate(self.user)
        resp = self.client.post("/api/data/update", {"section": "teacher_accounts", "data": []}, format="json")
        self.assertEqual(resp.status_code, 403)
        self.client.force_authenticate(self.teacher)
        resp = self.client.post("/api/data/update", {"section": "teacher_accounts", "data": []}, format="json")
        self.assertEqual(resp.status_code, 200)

    def test_passwords_scrubbed(self):
        self.client.force_authenticate(self.teacher)
        resp = self.client.post(
            "/api/data/update",
            {"section": "teacher_accounts", "data": [{"username": "x", "password": "secret", "__proto__": {"a": 1}}]},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        out = resp.json()["data"][0]
        self.assertNotIn("password", out)
        self.assertNotIn("__proto__", out)

    def test_scrub_recursive(self):
        self.assertEqual(_scrub({"a": 1, "password": "x", "n": {"password": "y", "b": 2}}), {"a": 1, "n": {"b": 2}})

    def test_sync_sections_allowlist(self):
        self.assertIn("classes", SYNC_SECTIONS)
        self.assertIn("notifications", SYNC_SECTIONS)
