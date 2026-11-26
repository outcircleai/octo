"""Flask test_client smoke & security regression tests for board/app.py.

Catches before_request/after_request wiring bugs (e.g. Issue #13: TypeError/NameError
on GET / or POST /api/*) and enforces auth + same-origin CSRF on mutating routes.
"""
import importlib
import os
import pathlib
import sys
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
BOARD_DIR = str(REPO / "board")


def _load_board_app():
    env = {
        "SESSION_SECRET": "test-secret-key-for-unit-tests-only-32chars",
        "ALLOWED_EMAILS": "owner@example.com",
        "BUCKET": "test-bucket",
        "GOOGLE_CLIENT_ID": "test-client-id.apps.googleusercontent.com",
        "CANONICAL_URL": "",
        "ENABLED_MODULES": "",
    }
    fake_db = mock.MagicMock()
    fake_col = mock.MagicMock()
    fake_col.limit.return_value.stream.return_value = []
    fake_col.order_by.return_value.limit.return_value.stream.return_value = []
    fake_db.collection.return_value = fake_col

    if BOARD_DIR not in sys.path:
        sys.path.insert(0, BOARD_DIR)
    for mod_name in ("app",):
        sys.modules.pop(mod_name, None)

    with mock.patch.dict(os.environ, env, clear=False), \
         mock.patch("google.cloud.firestore.Client", return_value=fake_db), \
         mock.patch("google.cloud.storage.Client", return_value=mock.MagicMock()):
        mod = importlib.import_module("app")
    mod.db = fake_db
    return mod


class TestBoardAppSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_board_app()
        cls.mod.app.config["TESTING"] = True
        cls.client = cls.mod.app.test_client()

    def test_get_root_returns_200_login_page(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Google", r.data)

    def test_unauthenticated_api_returns_401_no_500(self):
        r1 = self.client.get("/api/c/meldungen")
        self.assertEqual(r1.status_code, 401)
        r2 = self.client.post("/api/chat/ask", json={"frage": "hi"})
        self.assertEqual(r2.status_code, 401)

    def test_csrf_before_request_blocks_wrong_origin(self):
        r = self.client.post(
            "/api/chat/ask",
            json={"frage": "hi"},
            headers={"Origin": "https://evil.example.com"},
        )
        self.assertEqual(r.status_code, 403)

    def test_authenticated_list_meldungen_returns_200(self):
        tok = self.mod.sign("owner@example.com")
        self.client.set_cookie(self.mod.COOKIE, tok)
        r = self.client.get("/api/c/meldungen")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), {"docs": []})


if __name__ == "__main__":
    unittest.main()
