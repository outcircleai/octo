import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_calendar_mod():
    path = str(ROOT / "core" / "octo-calendar")
    loader = importlib.machinery.SourceFileLoader("octo_calendar_mod", path)
    spec = importlib.util.spec_from_loader("octo_calendar_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class _FakeResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestOctoCalendarOAuth(unittest.TestCase):
    def setUp(self):
        self.cal = _load_calendar_mod()

    def test_build_auth_url_readonly_vs_write(self):
        ro_url = self.cal.build_auth_url(write=False, client_id="cid-123")
        ro_qs = urllib.parse.parse_qs(urllib.parse.urlparse(ro_url).query)
        self.assertEqual(ro_qs["client_id"], ["cid-123"])
        self.assertEqual(ro_qs["scope"], [self.cal.SCOPE_READONLY])
        self.assertEqual(ro_qs["access_type"], ["offline"])

        wr_url = self.cal.build_auth_url(write=True, client_id="cid-123")
        wr_qs = urllib.parse.parse_qs(urllib.parse.urlparse(wr_url).query)
        self.assertEqual(wr_qs["scope"], [self.cal.SCOPE_EVENTS])
        # Never broad admin scope
        self.assertNotIn("https://www.googleapis.com/auth/calendar ", wr_qs["scope"][0] + " ")

    def test_extract_oauth_code(self):
        self.assertEqual(
            self.cal.extract_oauth_code("http://localhost/?code=4/abc-123&scope=x"),
            "4/abc-123",
        )
        self.assertEqual(self.cal.extract_oauth_code("raw-code-xyz"), "raw-code-xyz")
        with self.assertRaises(ValueError):
            self.cal.extract_oauth_code("http://localhost/?error=access_denied")
        with self.assertRaises(ValueError):
            self.cal.extract_oauth_code("http://localhost/?foo=bar")
        with self.assertRaises(ValueError):
            self.cal.extract_oauth_code("   ")

    def test_exchange_oauth_code_atomic_0600_and_token_priority(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = pathlib.Path(td)
            secrets_dir = cfg / "secrets"
            secrets_dir.mkdir(parents=True)
            # Create a competing gmail token that would sort before other names if not prioritized
            (secrets_dir / "a_gmail_token.json").write_text(
                json.dumps({"access_token": "old", "scopes": ["calendar.readonly"]}),
                encoding="utf-8",
            )
            self.cal.CFG_DIR = cfg

            def fake_urlopen(req, timeout=20):
                self.assertEqual(req.get_method(), "POST")
                return _FakeResp({
                    "access_token": "ya29.new-cal",
                    "refresh_token": "1//refresh-cal",
                    "expires_in": 3600,
                    "scope": self.cal.SCOPE_EVENTS,
                })

            with mock.patch.object(self.cal, "_find_oauth_client", return_value=("cid", "csec", self.cal.OAUTH_TOKEN_URL)), \
                 mock.patch.object(self.cal.urllib.request, "urlopen", side_effect=fake_urlopen):
                dest = self.cal.exchange_oauth_code("http://localhost/?code=testcode", write=True)

            self.assertEqual(dest, secrets_dir / "calendar_token.json")
            self.assertTrue(dest.is_file())
            mode = stat.S_IMODE(os.stat(dest).st_mode)
            self.assertEqual(mode, 0o600)
            saved = json.loads(dest.read_text(encoding="utf-8"))
            self.assertEqual(saved["access_token"], "ya29.new-cal")
            self.assertEqual(saved["refresh_token"], "1//refresh-cal")
            self.assertEqual(saved["scopes"], [self.cal.SCOPE_EVENTS])

            # Priority check: calendar_token.json must win over a_gmail_token.json
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("OCTO_CALENDAR_TOKEN", None)
                self.assertEqual(self.cal._find_calendar_token(), dest)


class TestOctoCalendarCRUD(unittest.TestCase):
    def setUp(self):
        self.cal = _load_calendar_mod()

    def test_backwards_compatible_bare_and_flag_list(self):
        captured_urls = []

        def fake_open(url, **kwargs):
            captured_urls.append(url)
            return _FakeResp({
                "items": [{
                    "id": "evt_1",
                    "summary": "Standup",
                    "start": {"dateTime": "2026-12-06T09:00:00+01:00"},
                    "end": {"dateTime": "2026-12-06T09:30:00+01:00"},
                    "location": "Meet",
                }]
            })

        with mock.patch.object(self.cal, "_open", side_effect=fake_open):
            buf = io.StringIO()
            with mock.patch.object(sys, "stdout", buf):
                rc = self.cal.main(["--days", "3", "--limit", "5"])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0]["id"], "evt_1")
            self.assertEqual(out[0]["summary"], "Standup")
            self.assertIn("maxResults=5", captured_urls[0])

    def test_create_event_payload_and_defaults(self):
        captured = {}

        def fake_open(url, *, data=None, headers=None, method=None, timeout=20):
            captured["url"] = url
            captured["method"] = method
            captured["body"] = json.loads(data.decode("utf-8"))
            return _FakeResp({
                "id": "evt_new",
                "summary": captured["body"]["summary"],
                "start": captured["body"]["start"],
                "end": captured["body"]["end"],
                "location": captured["body"].get("location", ""),
                "description": captured["body"].get("description", ""),
                "attendees": [{"email": "alice@example.com", "responseStatus": "needsAction"}],
                "htmlLink": "https://calendar.google.com/event?eid=evt_new",
            })

        with mock.patch.object(self.cal, "_open", side_effect=fake_open):
            res = self.cal.create_event(
                summary="Demo Call",
                start="2026-12-07T14:00:00+01:00",
                end="2026-12-07T14:30:00+01:00",
                location="Zoom",
                description="Product walkthrough",
                attendees=["alice@example.com, bob@example.com", "ALICE@example.com"],
            )

        self.assertEqual(captured["method"], "POST")
        self.assertIn("sendUpdates=none", captured["url"])
        self.assertEqual(captured["body"]["summary"], "Demo Call")
        self.assertEqual(captured["body"]["location"], "Zoom")
        self.assertEqual(captured["body"]["description"], "Product walkthrough")
        self.assertEqual(
            captured["body"]["attendees"],
            [{"email": "alice@example.com"}, {"email": "bob@example.com"}],
        )
        self.assertEqual(res["id"], "evt_new")
        self.assertEqual(res["htmlLink"], "https://calendar.google.com/event?eid=evt_new")

    def test_create_event_all_day_and_validation(self):
        with self.assertRaises(ValueError):
            self.cal.create_event(
                summary="Mixed",
                start="2026-12-07",
                end="2026-12-07T14:00:00+01:00",
            )
        with self.assertRaises(ValueError):
            self.cal.create_event(
                summary="Bad Attendee",
                start="2026-12-07",
                end="2026-12-08",
                attendees=["not-an-email"],
            )

        captured = {}

        def fake_open(url, *, data=None, headers=None, method=None, timeout=20):
            captured["url"] = url
            captured["body"] = json.loads(data.decode("utf-8"))
            return _FakeResp({"id": "evt_allday", **captured["body"]})

        with mock.patch.object(self.cal, "_open", side_effect=fake_open):
            res = self.cal.create_event(
                summary="Offsite",
                start="2026-12-07",
                end="2026-12-08",
                send_updates="all",
            )
        self.assertIn("sendUpdates=all", captured["url"])
        self.assertEqual(captured["body"]["start"], {"date": "2026-12-07"})
        self.assertEqual(captured["body"]["end"], {"date": "2026-12-08"})
        self.assertEqual(res["id"], "evt_allday")

    def test_update_event_partial_patch_and_empty_guard(self):
        with self.assertRaises(ValueError):
            self.cal.update_event("evt_1")

        captured = {}

        def fake_open(url, *, data=None, headers=None, method=None, timeout=20):
            captured["url"] = url
            captured["method"] = method
            captured["body"] = json.loads(data.decode("utf-8"))
            return _FakeResp({
                "id": "evt/1",
                "summary": "Renamed",
                "start": {"dateTime": "2026-12-07T14:00:00+01:00"},
                "end": {"dateTime": "2026-12-07T14:30:00+01:00"},
            })

        with mock.patch.object(self.cal, "_open", side_effect=fake_open):
            res = self.cal.update_event("evt/1", summary="Renamed", location="Room B")

        self.assertEqual(captured["method"], "PATCH")
        self.assertIn("/events/evt%2F1?sendUpdates=none", captured["url"])
        self.assertEqual(captured["body"], {"summary": "Renamed", "location": "Room B"})
        self.assertEqual(res["summary"], "Renamed")

    def test_403_write_includes_oauth_hint(self):
        err = urllib.error.HTTPError(
            url=self.cal.BASE,
            code=403,
            msg="Forbidden",
            hdrs=None,
            fp=io.BytesIO(b'{"error":{"message":"Insufficient Permission"}}'),
        )
        with mock.patch.object(self.cal, "_auth", return_value="tok"), \
             mock.patch.object(self.cal.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(RuntimeError) as ctx:
                self.cal._open(self.cal.BASE, data=b"{}", method="POST")
        self.assertIn("octo-calendar auth-url --write", str(ctx.exception))

    def test_no_delete_subcommand_hard_boundary(self):
        ap = self.cal._build_parser()
        with self.assertRaises(SystemExit):
            ap.parse_args(["delete", "evt_1"])


if __name__ == "__main__":
    unittest.main()
