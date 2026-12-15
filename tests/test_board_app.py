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

    def test_chat_threads_uses_indexed_queries_and_preserves_esc_and_archived_antwort(self):
        """Active threads come from where(archived==False) and archived preview from bounded order_by(archived_at)."""
        tok = self.mod.sign("owner@example.com")
        self.client.set_cookie(self.mod.COOKIE, tok)
        self.mod.CACHE.clear()

        s_active = mock.MagicMock()
        s_active.id = "c-active"
        s_active.to_dict.return_value = {
            "thread_id": "t-active", "zeit": "2026-12-01T10:00:00Z",
            "frage": "Aktive Frage", "status": "erledigt", "archived": False,
        }
        s_esc = mock.MagicMock()
        s_esc.id = "esc-timeout-1"
        s_esc.to_dict.return_value = {
            "thread_id": "esc_timeout_per-card-actions", "zeit": "2026-12-05T19:00:00Z",
            "frage": "", "card_thema": "Timeout-Eskalation (all): card-actions",
            "status": "erledigt", "archived": False,
        }
        s_arch_full = mock.MagicMock()
        s_arch_full.id = "c-arch"
        s_arch_full.exists = True
        s_arch_full.to_dict.return_value = {
            "thread_id": "t-old", "zeit": "2026-12-01T09:00:00Z",
            "archived_at": "2026-12-01T10:00:00Z",
            "archived": True, "frage": "Archivierte Frage",
            "antwort": "Volle Brain-Antwort im Archiv", "arm": "Brain",
        }

        chat_col = mock.MagicMock()
        chat_col.where.return_value.stream.return_value = [s_active, s_esc]
        chat_col.order_by.return_value.limit.return_value.stream.return_value = [s_arch_full]
        orig_col = self.mod.db.collection.return_value
        self.mod.db.collection.return_value = chat_col
        self.mod.db.document.return_value.get.return_value.exists = False
        try:
            r = self.client.get("/api/chat/threads")
        finally:
            self.mod.db.collection.return_value = orig_col
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        by_id = {t["id"]: t for t in body["threads"]}
        self.assertIn("t-active", by_id)
        self.assertIn("esc_timeout_per-card-actions", by_id)
        self.assertTrue(by_id["esc_timeout_per-card-actions"]["title"].startswith("🔴 "))
        self.assertEqual(by_id["esc_timeout_per-card-actions"]["cardId"], "")
        self.assertEqual(len(body["archived"]), 1)
        self.assertEqual(body["archived"][0]["antwort"], "Volle Brain-Antwort im Archiv")

    def test_api_doc_write_allowlist_and_static_cache_headers(self):
        """F2/F5: /api/d/ only allows the 5 exact UI write targets; static assets keep public Cache-Control."""
        tok = self.mod.sign("owner@example.com")
        self.client.set_cookie(self.mod.COOKIE, tok)
        hdrs = {"Origin": "http://localhost"}

        # Disallowed writes must return 403
        for method, path, payload in (
            ("PUT", "/api/d/system/learned_rules", {"rules": []}),
            ("PATCH", "/api/d/system/job_rules", {"jobs": {}}),
            ("PUT", "/api/d/system/connectors", {"connectors": []}),
            ("PATCH", "/api/d/system/apps", {"apps": []}),
            ("PUT", "/api/d/meeting_live_control/s1", {"cmd": "x"}),
            ("PATCH", "/api/d/chat/c1", {"antwort": "spoofed"}),
            ("DELETE", "/api/d/stopps/s1", None),
        ):
            fn = getattr(self.client, method.lower())
            r = fn(path, json=payload, headers=hdrs) if payload is not None else fn(path, headers=hdrs)
            self.assertEqual(r.status_code, 403, f"Expected 403 for {method} {path}")

        # Allowed UI writes must return 200
        self.mod.db.document.return_value.get.return_value.exists = False
        for method, path, payload in (
            ("PATCH", "/api/d/meldungen/m1", {"status": "erledigt", "ergebnis": "verwerfen"}),
            ("PUT", "/api/d/stopps/all-1", {"name": "all", "aktiv": True}),
            ("PATCH", "/api/d/chat/c1", {"cancel_requested": True}),
            ("PATCH", "/api/d/system/content_calendar", {"posts": []}),
            ("PUT", "/api/d/system/usage_limits", {"pools": {}}),
        ):
            fn = getattr(self.client, method.lower())
            r = fn(path, json=payload, headers=hdrs)
            self.assertEqual(r.status_code, 200, f"Expected 200 for {method} {path}")

        # Static assets preserve public Cache-Control while API & authenticated HTML stay no-store
        r_stt = self.client.get("/stt.js")
        self.assertEqual(r_stt.status_code, 200)
        self.assertIn("max-age=86400", r_stt.headers.get("Cache-Control", ""))
        r_index = self.client.get("/")
        self.assertEqual(r_index.status_code, 200)
        self.assertEqual(r_index.headers.get("Cache-Control"), "no-store")
        r_api = self.client.get("/api/health")
        self.assertEqual(r_api.headers.get("Cache-Control"), "no-store")

    def test_api_system_update_enqueues_v3_job_and_enforces_guards(self):
        """POST /api/system/update requires auth, blocks on NOT-AUS/running, and enqueues v3 slow job."""
        hdrs = {"Origin": "http://localhost"}
        self.client.delete_cookie(self.mod.COOKIE)
        r_unauth = self.client.post("/api/system/update", json={}, headers=hdrs)
        self.assertEqual(r_unauth.status_code, 401)

        tok = self.mod.sign("owner@example.com")
        self.client.set_cookie(self.mod.COOKIE, tok)

        # 1) Normal happy path -> enqueues queue/sys-update-* + updates system/update_status
        written = {}
        orig_doc = self.mod.db.document
        orig_col = self.mod.db.collection
        try:
            def fake_col(name):
                c = mock.MagicMock()
                c.stream.return_value = []
                c.where.return_value.stream.return_value = []
                return c

            def fake_doc(path):
                d = mock.MagicMock()
                d.set.side_effect = lambda data, **kw: written.__setitem__(path, data)
                return d

            self.mod.db.collection = fake_col
            self.mod.db.document = fake_doc
            r_ok = self.client.post("/api/system/update", json={}, headers=hdrs)
            self.assertEqual(r_ok.status_code, 200)
            body = r_ok.get_json()
            self.assertTrue(body["ok"])
            qid = body["queue_id"]
            self.assertIn(f"queue/{qid}", written)
            qdoc = written[f"queue/{qid}"]
            self.assertEqual(qdoc["status"], "queued")
            self.assertEqual(qdoc["lane"], "slow")
            self.assertEqual(qdoc["resource"], "system-update")
            self.assertEqual(qdoc["timeout_s"], 600)
            self.assertEqual(qdoc["retry_mode"], "no_auto_retry")
            self.assertTrue(qdoc["owner_approved"])
            self.assertTrue(qdoc["allow_worker_restart"])
            self.assertEqual(qdoc["cmd"], ["~/.local/bin/octo-setup", "update"])
            self.assertEqual(written["system/update_status"]["status"], "queued")
            self.assertEqual(self.mod.readcache.ttl_for("d/system/update_status"), 5)

            # 2) Duplicate active update -> 409 (single-field status IN query, no .limit truncation)
            active_q = mock.MagicMock(id="sys-update-1")
            active_q.to_dict.return_value = {"status": "running", "job_key": "system-update"}
            def fake_col_busy(name):
                c = mock.MagicMock()
                c.stream.return_value = []
                c.where.return_value.stream.return_value = [active_q] if name == "queue" else []
                return c
            self.mod.db.collection = fake_col_busy
            r_busy = self.client.post("/api/system/update", json={}, headers=hdrs)
            self.assertEqual(r_busy.status_code, 409)

            # 3) Global NOT-AUS active -> 409 (full stopps stream, no .limit truncation)
            active_stop = mock.MagicMock(id="all-2026-12-04")
            active_stop.to_dict.return_value = {"name": "all", "aktiv": True}
            def fake_col_stop(name):
                c = mock.MagicMock()
                c.stream.return_value = [active_stop] if name == "stopps" else []
                c.where.return_value.stream.return_value = []
                return c
            self.mod.db.collection = fake_col_stop
            r_stop = self.client.post("/api/system/update", json={}, headers=hdrs)
            self.assertEqual(r_stop.status_code, 409)
        finally:
            self.mod.db.document = orig_doc
            self.mod.db.collection = orig_col

    def test_api_bootstrap_and_split_assets(self):
        """GET /api/bootstrap enforces auth, maps db.get_all by snap.id, honors ETag/304, and split assets revalidate."""
        # 1) Unauthenticated -> 401
        r_unauth = self.client.get("/api/bootstrap")
        self.assertEqual(r_unauth.status_code, 401)

        # 2) Authenticated + out-of-order db.get_all snaps + meldungen/stopps
        self.client.set_cookie(self.mod.COOKIE, self.mod.sign("owner@example.com"))
        self.mod.CACHE.clear()
        orig_get_all = getattr(self.mod.db, "get_all", None)
        orig_doc = self.mod.db.document
        orig_col = self.mod.db.collection
        try:
            snaps = [
                mock.MagicMock(id="zeitplan", exists=True, to_dict=mock.MagicMock(return_value={"eintraege": []})),
                mock.MagicMock(id="evals_status", exists=True, to_dict=mock.MagicMock(return_value={"passed": 6, "total": 6})),
            ]
            self.mod.db.get_all = mock.MagicMock(return_value=snaps)
            self.mod.db.document = mock.MagicMock(
                side_effect=lambda path: mock.MagicMock(get=mock.MagicMock(return_value=mock.MagicMock(exists=False, to_dict=mock.MagicMock(return_value={}))))
            )
            m_doc = mock.MagicMock(id="card-1")
            m_doc.to_dict.return_value = {"status": "erledigt", "thema": "Done card", "signiert": True}
            s_doc = mock.MagicMock(id="all-old")
            s_doc.to_dict.return_value = {"name": "all", "aufgehoben": True, "aktiv": False}

            def fake_col(name):
                c = mock.MagicMock()
                if name == "meldungen":
                    c.order_by.return_value.limit.return_value.stream.return_value = [m_doc]
                elif name == "stopps":
                    c.limit.return_value.stream.return_value = [s_doc]
                elif name == "chat":
                    c.select.return_value.stream.return_value = []
                    c.stream.return_value = []
                else:
                    c.stream.return_value = []
                return c

            self.mod.db.collection = fake_col

            r_bad = self.client.get("/api/bootstrap?thread=../etc")
            self.assertEqual(r_bad.status_code, 400)

            r = self.client.get("/api/bootstrap?thread=default")
            self.assertEqual(r.status_code, 200)
            data = r.get_json()
            self.assertEqual(data["system"]["evals_status"]["passed"], 6)
            self.assertEqual(data["system"]["zeitplan"]["eintraege"], [])
            self.assertEqual(data["meldungen"][0]["id"], "card-1")
            self.assertEqual(data["stopps"][0]["id"], "all-old")
            etag = r.headers.get("ETag")
            self.assertTrue(etag)
            self.assertEqual(r.headers.get("Cache-Control"), "no-store")

            r304 = self.client.get("/api/bootstrap?thread=default", headers={"If-None-Match": etag})
            self.assertEqual(r304.status_code, 304)

            # 3) Split static assets served with revalidation Cache-Control
            for route in ("/board.css", "/board-core.js", "/board-chat.js"):
                ra = self.client.get(route)
                self.assertEqual(ra.status_code, 200, route)
                self.assertIn("max-age=0", ra.headers.get("Cache-Control", ""), route)
                self.assertIn("must-revalidate", ra.headers.get("Cache-Control", ""), route)
        finally:
            if orig_get_all is None:
                try:
                    delattr(self.mod.db, "get_all")
                except Exception:
                    pass
            else:
                self.mod.db.get_all = orig_get_all
            self.mod.db.document = orig_doc
            self.mod.db.collection = orig_col


class TestFrontendHardeningInvariants(unittest.TestCase):
    """Static regression checks for split board assets & meeting.html security and bug fixes."""

    def test_frontend_xss_and_broken_handler_invariants(self):
        board_static = REPO / "board" / "static"
        board_markup = (board_static / "board.html").read_text(encoding="utf-8")
        board_html = "\n".join(
            (board_static / name).read_text(encoding="utf-8")
            for name in ("board.html", "board.css", "board-core.js", "board-chat.js")
        )
        meeting_html = (board_static / "meeting.html").read_text(encoding="utf-8")
        app_py = (REPO / "board" / "app.py").read_text(encoding="utf-8")

        # Split assets properly wired & served with revalidation
        for asset in ("/board.css", "/board-core.js", "/board-chat.js"):
            self.assertIn(asset, board_markup)
            self.assertIn(f'@app.route("{asset}")', app_py)
        self.assertIn('@app.route("/api/bootstrap")', app_py)
        self.assertIn("/api/bootstrap?thread=", board_html)
        self.assertIn("sys_docs[snap.id] = snap.to_dict()", app_py)

        # F1: No inline onclick string interpolation for releaseStop / selectChatCtx / toggleOctoApp
        self.assertNotIn("onclick=\"releaseStop(", board_html)
        self.assertNotIn("onclick=\"selectChatCtx(", board_html)
        self.assertNotIn("toggleOctoApp('", board_html)

        # F3: Fixed broken handlers & reject codes
        self.assertNotIn("toggleSketch(true)", meeting_html)
        self.assertIn("toggleSketchFlag(true)", meeting_html)
        self.assertIn('"verwerfen"', board_html)
        self.assertIn('"dismiss"', board_html)
        self.assertNotIn("var(--amber)", board_html)

        # F5: Lazy mermaid loader & ETag If-None-Match
        self.assertNotIn('<script src="/mermaid.min.js"></script>', meeting_html)
        self.assertIn("ensureMermaid", meeting_html)
        self.assertIn("If-None-Match", board_html)

        # 1-Click Update button uses delegated handler (no inline onclick)
        self.assertIn('data-system-update="1"', board_html)
        self.assertIn("/api/system/update", board_html)
        self.assertNotIn("onclick=\"triggerSystemUpdate(", board_html)

        # Queue-worker cards must show real click effect instead of "Nur Quittung/Notiz" fallback
        self.assertIn("m.karte && m.karte.click_effect", board_html)
        self.assertIn("m.queue_job_id && !m.no_approve", board_html)

    def test_unwrap_list_flattens_bootstrap_array_and_docs_shapes(self):
        """Behavioral contract test: unwrapList must flatten [{id, data}] arrays returned by /api/bootstrap."""
        import json
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            nvm_nodes = sorted(pathlib.Path.home().glob(".nvm/versions/node/*/bin/node"), reverse=True)
            node = str(nvm_nodes[0]) if nvm_nodes else None
        self.assertIsNotNone(node, "node binary not found")

        core_js = (REPO / "board" / "static" / "board-core.js").read_text(encoding="utf-8")
        m = re.search(r"^function unwrapList\s*\([^)]*\)\s*\{[\s\S]*?^\}", core_js, re.MULTILINE)
        self.assertIsNotNone(m, "unwrapList function not found in board-core.js")

        script = (
            m.group(0)
            + "\n"
            + """
const bootMeld = [
  { id: "m1", data: { status: "erledigt", thema: "Old done card", signiert: true } },
  { id: "m2", data: { status: "offen", thema: "Signed card", signiert: true } },
];
const bootStopps = [
  { id: "all-old", data: { name: "all", aufgehoben: true, aktiv: false } },
  { id: "all-live", data: { name: "all", aktiv: true } },
];
const wrapped = { docs: [{ id: "m3", data: { status: "offen", thema: "Legacy wrapped" } }] };
const alreadyFlat = [{ id: "m4", status: "offen", thema: "Already flat" }];
console.log(JSON.stringify({
  meld: unwrapList(bootMeld),
  stopps: unwrapList(bootStopps),
  wrapped: unwrapList(wrapped),
  flat: unwrapList(alreadyFlat),
}));
"""
        )
        proc = subprocess.run([node, "-e", script], text=True, capture_output=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)

        # Bootstrap array of {id, data} MUST be flattened so status/signiert/aufgehoben are top-level
        self.assertEqual(out["meld"][0]["id"], "m1")
        self.assertEqual(out["meld"][0]["status"], "erledigt")
        self.assertTrue(out["meld"][1]["signiert"])
        self.assertEqual(out["stopps"][0]["name"], "all")
        self.assertTrue(out["stopps"][0]["aufgehoben"])
        self.assertFalse(out["stopps"][0]["aktiv"])
        self.assertTrue(out["stopps"][1]["aktiv"])
        self.assertEqual(out["wrapped"][0]["thema"], "Legacy wrapped")
        self.assertEqual(out["flat"][0]["thema"], "Already flat")

    def test_fetch_chat_threads_avoids_full_collection_scan(self):
        """_fetch_chat_threads must query active docs (`archived == False`) + bounded `archived_at` preview, never full scan."""
        if not HAS_FLASK:
            self.skipTest("flask not installed in local CLI venv")
        mod = _load_board_app()
        fake_db = mock.MagicMock()
        titles_snap = mock.MagicMock()
        titles_snap.exists = True
        titles_snap.to_dict.return_value = {"t-custom": "Renamed Tab"}
        fake_db.document.return_value.get.return_value = titles_snap

        active_snap = mock.MagicMock()
        active_snap.id = "c-active-1"
        active_snap.to_dict.return_value = {
            "thread_id": "t-custom",
            "zeit": "2026-12-13T05:00:00Z",
            "frage": "Status check",
            "status": "erledigt",
            "archived": False,
        }
        arch_snap = mock.MagicMock()
        arch_snap.id = "c-arch-1"
        arch_snap.to_dict.return_value = {
            "thread_id": "t-old",
            "zeit": "2026-12-12T10:00:00Z",
            "archived_at": "2026-12-12T12:00:00Z",
            "frage": "Old question",
            "antwort": "Old answer",
            "arm": "Brain",
            "archived": True,
        }
        unarch_with_ts = mock.MagicMock()
        unarch_with_ts.id = "c-stray"
        unarch_with_ts.to_dict.return_value = {
            "thread_id": "t-custom",
            "archived_at": "2026-12-12T11:00:00Z",
            "archived": False,
        }

        chat_col = mock.MagicMock()
        chat_col.where.return_value.stream.return_value = [active_snap]
        chat_col.order_by.return_value.limit.return_value.stream.return_value = [arch_snap, unarch_with_ts]
        fake_db.collection.return_value = chat_col

        orig_db = mod.db
        mod.db = fake_db
        try:
            res = mod._fetch_chat_threads()
        finally:
            mod.db = orig_db

        # Must NOT do a full-collection .select()/.stream() or extra db.get_all round-trip
        chat_col.select.assert_not_called()
        chat_col.stream.assert_not_called()
        fake_db.get_all.assert_not_called()
        chat_col.where.assert_called_once()
        chat_col.order_by.assert_called_once_with("archived_at", direction=mod.firestore.Query.DESCENDING)
        chat_col.order_by.return_value.limit.assert_called_once_with(30)
        self.assertEqual(len(res["threads"]), 1)
        self.assertEqual(res["threads"][0]["id"], "t-custom")
        self.assertEqual(res["threads"][0]["title"], "Renamed Tab")
        self.assertEqual(len(res["archived"]), 1)
        self.assertEqual(res["archived"][0]["id"], "c-arch-1")
        self.assertEqual(res["archived"][0]["antwort"], "Old answer")

    def test_fetch_default_chat_thread_filters_unarchived(self):
        """_fetch_chat_thread('default') must query `archived == False`, never stream the full chat collection."""
        if not HAS_FLASK:
            self.skipTest("flask not installed in local CLI venv")
        mod = _load_board_app()
        fake_db = mock.MagicMock()
        s_def = mock.MagicMock()
        s_def.id = "c-1"
        s_def.to_dict.return_value = {"thread_id": "default", "zeit": "2026-12-13T05:00:00Z", "archived": False}
        s_other = mock.MagicMock()
        s_other.id = "c-2"
        s_other.to_dict.return_value = {"thread_id": "t-2", "zeit": "2026-12-13T05:01:00Z", "archived": False}
        chat_col = mock.MagicMock()
        chat_col.where.return_value.stream.return_value = [s_def, s_other]
        fake_db.collection.return_value = chat_col

        orig_db = mod.db
        mod.db = fake_db
        try:
            res = mod._fetch_chat_thread("default")
        finally:
            mod.db = orig_db

        chat_col.stream.assert_not_called()
        chat_col.where.assert_called_once()
        self.assertEqual([d["id"] for d in res["docs"]], ["c-1"])

    def test_api_bootstrap_reuses_single_chat_query_and_openfirst_meldungen(self):
        """GET /api/bootstrap must not double-scan `chat` for active_thread and must clear MELDUNGEN_CACHE on CACHE.clear()."""
        if not HAS_FLASK:
            self.skipTest("flask not installed in local CLI venv")
        mod = _load_board_app()
        client = mod.app.test_client()
        client.set_cookie(mod.COOKIE, mod.sign("owner@example.com"))
        mod.CACHE.clear()
        orig_db = mod.db
        try:
            fake_db = mock.MagicMock()
            fake_db.get_all = mock.MagicMock(return_value=[])
            fake_db.document = mock.MagicMock(
                side_effect=lambda path: mock.MagicMock(get=mock.MagicMock(return_value=mock.MagicMock(exists=False, to_dict=mock.MagicMock(return_value={}))))
            )
            m_open = mock.MagicMock(id="m-open")
            m_open.to_dict.return_value = {"status": "offen", "thema": "Open card", "erstellt": "2026-12-15T09:00:00Z"}
            s_def = mock.MagicMock(id="c-1")
            s_def.to_dict.return_value = {"thread_id": "default", "zeit": "2026-12-15T09:00:00Z", "frage": "hi", "archived": False}
            chat_col = mock.MagicMock()
            chat_col.where.return_value.stream.return_value = [s_def]
            chat_col.order_by.return_value.limit.return_value.stream.return_value = []
            meld_col = mock.MagicMock()
            meld_col.order_by.return_value.limit.return_value.stream.return_value = [m_open]
            meld_col.where.return_value.stream.return_value = [m_open]
            stopps_col = mock.MagicMock()
            stopps_col.limit.return_value.stream.return_value = []

            def fake_col(name):
                if name == "chat":
                    return chat_col
                if name == "meldungen":
                    return meld_col
                if name == "stopps":
                    return stopps_col
                return mock.MagicMock()

            fake_db.collection = fake_col
            mod.db = fake_db

            r = client.get("/api/bootstrap?thread=default")
            self.assertEqual(r.status_code, 200)
            body = r.get_json()
            self.assertNotIn("_active_by_tid", body)
            self.assertEqual([d["id"] for d in body["active_thread"]["docs"]], ["c-1"])
            self.assertEqual(chat_col.where.call_count, 1, "Bootstrap must scan active chat docs once, not twice")
            self.assertEqual(meld_col.order_by.call_count, 1)

            # Clearing CACHE resets MELDUNGEN_CACHE too so writes/tests never see stale cards
            mod.CACHE.clear()
            self.assertIsNone(mod.MELDUNGEN_CACHE.docs)

            # Observing a newly finished Brain reply via GET /api/d/chat/<cid> must immediately
            # invalidate bootstrap cache so the finished reply never vanishes on the next loadAll().
            mod._SEEN_DONE_CHAT.clear()
            s_def.to_dict.return_value = {"thread_id": "default", "zeit": "2026-12-15T09:00:00Z", "frage": "hi", "status": "offen", "archived": False}
            r1 = client.get("/api/bootstrap?thread=default")
            self.assertEqual(r1.status_code, 200)
            self.assertIsNone(r1.get_json()["active_thread"]["docs"][0].get("antwort"))

            done_doc = {"thread_id": "default", "zeit": "2026-12-15T09:00:00Z", "frage": "hi", "status": "erledigt", "antwort": "Done!", "archived": False}
            s_def.to_dict.return_value = done_doc
            fake_db.document = mock.MagicMock(
                side_effect=lambda path: mock.MagicMock(
                    get=mock.MagicMock(
                        return_value=mock.MagicMock(exists=(path == "chat/c-1"), to_dict=mock.MagicMock(return_value=done_doc if path == "chat/c-1" else {}))
                    )
                )
            )
            rd = client.get("/api/d/chat/c-1")
            self.assertEqual(rd.status_code, 200)
            r2 = client.get("/api/bootstrap?thread=default")
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.get_json()["active_thread"]["docs"][0].get("antwort"), "Done!")
        finally:
            mod.db = orig_db
            mod.CACHE.clear()
            mod._SEEN_DONE_CHAT.clear()


if __name__ == "__main__":
    unittest.main()
