"""Static AST invariant checks + Flask test_client smoke tests for board/app.py.

Catches before_request/after_request signature bugs and undefined globals (Issue #13)
even in environments without Flask installed, and runs full HTTP test_client checks
whenever Flask is available.
"""
import ast
import builtins
import importlib
import os
import pathlib
import sys
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
BOARD_DIR = str(REPO / "board")
APP_PY = REPO / "board" / "app.py"

try:
    import flask  # noqa: F401
    HAS_FLASK = True
except ImportError:
    HAS_FLASK = False


class TestBoardAppStaticInvariants(unittest.TestCase):
    """Zero-dependency AST checks that would have caught Issue #13 immediately."""

    @classmethod
    def setUpClass(cls):
        cls.src = APP_PY.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.src, filename=str(APP_PY))

    def test_before_and_after_request_hook_signatures(self):
        before_names = []
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            for dec in node.decorator_list:
                if isinstance(dec, ast.Attribute) and dec.attr == "before_request":
                    before_names.append(node.name)
                    req_args = len(node.args.args) - len(node.args.defaults)
                    self.assertEqual(
                        req_args, 0,
                        f"@app.before_request handler {node.name}() takes {req_args} required args (must be 0)",
                    )
                elif isinstance(dec, ast.Attribute) and dec.attr == "after_request":
                    req_args = len(node.args.args) - len(node.args.defaults)
                    self.assertEqual(
                        req_args, 1,
                        f"@app.after_request handler {node.name}() takes {req_args} required args (must be 1)",
                    )
        self.assertIn("_csrf_same_origin", before_names, "_csrf_same_origin must be registered as @app.before_request")

    def test_no_undefined_cards_or_dead_module_refs(self):
        defined = set(dir(builtins))
        for node in self.tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defined.add(node.name)
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        defined.add(t.id)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    defined.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    defined.add(alias.asname or alias.name)
        for forbidden in ("CARDS", "exec_grant", "actions"):
            for node in ast.walk(self.tree):
                if isinstance(node, ast.Name) and node.id == forbidden and isinstance(node.ctx, ast.Load):
                    self.assertIn(forbidden, defined, f"Undefined reference to removed symbol {forbidden!r} in board/app.py")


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
    sys.modules.pop("app", None)

    fake_google = mock.MagicMock()
    fake_google.firestore.Client.return_value = fake_db
    fake_google.storage.Client.return_value = mock.MagicMock()

    with mock.patch.dict(os.environ, env, clear=False), \
         mock.patch.dict(sys.modules, {
             "google": fake_google,
             "google.cloud": fake_google,
             "google.cloud.firestore": fake_google.firestore,
             "google.cloud.storage": fake_google.storage,
             "google.oauth2": fake_google,
             "google.oauth2.id_token": fake_google,
             "google.auth": fake_google,
             "google.auth.transport": fake_google,
             "google.auth.transport.requests": fake_google,
         }):
        mod = importlib.import_module("app")
    mod.db = fake_db
    return mod


@unittest.skipUnless(HAS_FLASK, "flask not installed in local CLI venv")
class TestBoardAppSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_board_app()
        cls.mod.app.config["TESTING"] = True

    def setUp(self):
        self.client = self.mod.app.test_client()
        self.mod.CACHE.clear()

    def test_get_root_returns_200_login_page(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Google", r.data)

    def test_unauthenticated_api_returns_401_no_500(self):
        self.assertEqual(self.client.get("/api/c/meldungen").status_code, 401)
        self.assertEqual(self.client.post("/api/chat/ask", json={"frage": "hi"}).status_code, 401)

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

    def test_archive_thread_sets_cancel_requested_on_active_turns(self):
        """Issue #17: archiving a tab must cancel any offen/streaming docs to prevent ghost locks."""
        tok = self.mod.sign("owner@example.com")
        self.client.set_cookie(self.mod.COOKIE, tok)
        s_streaming = mock.MagicMock()
        s_streaming.to_dict.return_value = {"thread_id": "t-1", "status": "streaming"}
        s_done = mock.MagicMock()
        s_done.to_dict.return_value = {"thread_id": "t-1", "status": "erledigt"}
        self.mod.db.collection.return_value.where.return_value.stream.return_value = [s_streaming, s_done]
        r = self.client.post("/api/chat/thread/t-1/archive", headers={"Origin": "http://localhost"})
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["archived"], 2)
        self.assertEqual(body["cancelled"], 1)
        call_streaming = s_streaming.reference.set.call_args[0][0]
        self.assertTrue(call_streaming.get("archived"))
        self.assertTrue(call_streaming.get("cancel_requested"))
        call_done = s_done.reference.set.call_args[0][0]
        self.assertTrue(call_done.get("archived"))
        self.assertNotIn("cancel_requested", call_done)

    def test_chat_threads_keeps_legacy_docs_and_archived_antwort(self):
        """Phase 0 ratchet: legacy chat docs without 'archived' stay visible and archived_preview includes 'antwort'."""
        tok = self.mod.sign("owner@example.com")
        self.client.set_cookie(self.mod.COOKIE, tok)
        self.mod.CACHE.clear()

        s_legacy = mock.MagicMock()
        s_legacy.id = "c-legacy"
        s_legacy.to_dict.return_value = {
            "thread_id": "t-legacy", "zeit": "2026-12-01T10:00:00Z",
            "frage": "Legacy Frage ohne archived Feld", "status": "erledigt",
        }
        s_arch_meta = mock.MagicMock()
        s_arch_meta.id = "c-arch"
        s_arch_meta.to_dict.return_value = {
            "thread_id": "t-old", "zeit": "2026-12-01T09:00:00Z",
            "archived": True, "frage": "Archivierte Frage", "status": "erledigt",
        }
        s_arch_full = mock.MagicMock()
        s_arch_full.id = "c-arch"
        s_arch_full.exists = True
        s_arch_full.to_dict.return_value = {
            "thread_id": "t-old", "zeit": "2026-12-01T09:00:00Z",
            "archived": True, "frage": "Archivierte Frage",
            "antwort": "Volle Brain-Antwort im Archiv", "arm": "Brain",
        }

        self.mod.db.collection.return_value.select.return_value.stream.return_value = [s_legacy, s_arch_meta]
        self.mod.db.document.return_value.get.return_value.exists = False
        self.mod.db.get_all.return_value = [s_arch_full]

        r = self.client.get("/api/chat/threads")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        thread_ids = [t["id"] for t in body["threads"]]
        self.assertIn("t-legacy", thread_ids)
        self.assertEqual(len(body["archived"]), 1)
        self.assertEqual(body["archived"][0]["antwort"], "Volle Brain-Antwort im Archiv")


if __name__ == "__main__":
    unittest.main()
