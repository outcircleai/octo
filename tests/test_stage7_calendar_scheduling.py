"""Stage 7 tests: Goal weekdays scheduling, card run_after delayed execution, and Calendar board asset."""
from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
for p in (ROOT / "core", ROOT / "board"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import octo_goals
from octo_policy import action_version, validate_action
from octo_store import OctoStore
from octo_worker import SlimWorker
from app import BoardApp
from http_utils import Req
from store import SQLiteBoardStore


class TestCalendarAndScheduling(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db_path = str(pathlib.Path(self._td.name) / "octo.db")
        self.store = OctoStore(db_path=self.db_path)
        self.bstore = SQLiteBoardStore(self.store)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_goal_weekdays_validation_and_worker_enforcement(self) -> None:
        doc, err = octo_goals.sanitize_goal_doc(
            "weekly-post",
            {
                "name": "Weekly Content",
                "scope": "content",
                "cmd": ["/usr/bin/python3", "-c", "print('{}')"],
                "daily_at": "09:00",
                "weekdays": ["mon", "thu"],
            },
            now_iso="2026-12-18T10:00:00Z",
        )
        self.assertEqual(err, "")
        assert doc is not None
        self.assertEqual(doc["weekdays"], [0, 3])
        self.store.set_doc("goals/weekly-post", doc)

        # Invalid weekday inputs must fail closed (including prefix traps like "month")
        for bad in (["funday"], ["month"], [7], [-1], [True], "nope"):
            _, berr = octo_goals.sanitize_goal_doc(
                "bad-wd",
                {"name": "Bad", "cmd": ["/usr/bin/python3"], "daily_at": "09:00", "weekdays": bad},
                now_iso="2026-12-18T10:00:00Z",
            )
            self.assertEqual(berr, "invalid_weekdays")

        # 2026-12-18 is Friday (weekday 4) -> must NOT schedule Mon/Thu goal
        fri_clock = lambda: datetime(2026, 12, 18, 9, 30, tzinfo=timezone.utc)
        w_fri = SlimWorker(self.store, {}, clock=fri_clock)
        self.assertEqual(w_fri.ensure_scheduled_jobs(), [])

        # 2026-12-21 is Monday (weekday 0) -> MUST schedule Mon/Thu goal at 09:30 CET (08:30 UTC)
        mon_clock = lambda: datetime(2026, 12, 21, 8, 30, tzinfo=timezone.utc)
        w_mon = SlimWorker(self.store, {}, clock=mon_clock)
        enq = w_mon.ensure_scheduled_jobs()
        self.assertEqual(enq, ["goal-weekly-post-2026-12-21"])

    def test_card_run_after_delays_execution_and_respects_not_aus(self) -> None:
        raw_act = {
            "op": "mcp.call",
            "params": {"server": "social", "tool": "post_update", "arguments": {"text": "Hello"}},
            "action_class": 3,
            "retry_mode": "no_auto_retry",
            "idempotency_key": "post-2026-12-21",
        }
        canonical, err = validate_action(raw_act)
        self.assertIsNone(err)
        assert canonical is not None
        ver = action_version(canonical)
        self.store.set_doc("cards/c-sched", {
            "title": "Scheduled Post",
            "source": "content",
            "scope": "content",
            "action": canonical,
            "action_class": 3,
            "action_version": ver,
            "run_after": "2026-12-21T08:00:00Z",
            "status": "open",
            "created_at": "2026-12-18T19:00:00Z",
            "updated_at": "2026-12-18T19:00:00Z",
        })

        # Naive timestamp override must be rejected
        code, res = self.bstore.approve_card_tx(
            "c-sched", expected_version=ver, user="owner",
            now_s="2026-12-18T19:05:00Z", stops=set(), run_after="2026-12-21T08:00:00",
        )
        self.assertEqual(code, 400)
        self.assertEqual(res["error"], "invalid_run_after")

        # Valid approval uses card's future run_after
        code, res = self.bstore.approve_card_tx(
            "c-sched", expected_version=ver, user="owner",
            now_s="2026-12-18T19:05:00Z", stops=set(),
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["run_at"], "2026-12-21T08:00:00Z")
        qdoc = self.store.get_doc("queue/card-c-sched")
        assert qdoc is not None
        self.assertEqual(qdoc["run_at"], "2026-12-21T08:00:00Z")

        # Worker BEFORE run_after must NOT claim it, and publish_health must NOT count future jobs as due queued_count
        w_early = SlimWorker(self.store, {}, clock=lambda: datetime(2026, 12, 21, 7, 59, tzinfo=timezone.utc))
        self.assertIsNone(w_early.claim_next("fast"))
        self.assertTrue(w_early.publish_health())
        h_early = self.store.get_doc("system/health")
        assert h_early is not None
        self.assertEqual(h_early["queued_count"], 0)
        self.assertEqual(h_early["scheduled_count"], 1)

        # If NOT-AUS is activated before run_after, worker refuses fail-closed even when due
        self.store.set_doc("stopps/all", {"scope": "all", "active": True})
        w_stopped = SlimWorker(self.store, {}, clock=lambda: datetime(2026, 12, 21, 8, 5, tzinfo=timezone.utc))
        self.assertIsNone(w_stopped.claim_next("fast"))

        # Clear NOT-AUS -> due job IS claimed
        self.store.delete_doc("stopps/all")
        w_due = SlimWorker(self.store, {}, clock=lambda: datetime(2026, 12, 21, 8, 5, tzinfo=timezone.utc))
        claimed = w_due.claim_next("fast")
        assert claimed is not None
        self.assertEqual(claimed["id"], "card-c-sched")

    def test_board_serves_calendar_asset_and_tab(self) -> None:
        app = BoardApp(self.bstore, secret=b"test-secret-bytes-1234", password_hash="x")
        code, _, data = app._handle(Req("GET", "/board-cal.js", "", {}, {}, b"", "http", "127.0.0.1:8787"))
        self.assertEqual(code, 200)
        self.assertIn(b"OctoCal", data)
        self.assertIn(b"planned_titles", data)
        self.assertIn(b"cal-row-ok", data)
        self.assertIn(b"goalTodayState", data)
        css_bytes = (ROOT / "board" / "static" / "board.css").read_bytes()
        self.assertIn(b".cal-row-ok", css_bytes)
        html_bytes = (ROOT / "board" / "static" / "board.html").read_bytes()
        self.assertIn(b'data-tab="calendar"', html_bytes)
        self.assertIn(b"/board-cal.js", html_bytes)

    def test_goal_planned_titles_sanitization(self) -> None:
        raw_titles = {f"2026-12-{d:02d}": f"Item {d}" for d in range(1, 32)}
        raw_titles["2027-01-01"] = "Over-cap item"
        raw_titles["not-a-date"] = "Invalid key"
        raw_titles["2026-12-20"] = "  " + ("X" * 200)
        doc, err = octo_goals.sanitize_goal_doc(
            "planned-goal",
            {
                "name": "Planned Goal",
                "scope": "content",
                "cmd": ["/usr/bin/python3", "-c", "print('{}')"],
                "daily_at": "09:00",
                "planned_titles": raw_titles,
            },
            now_iso="2026-12-19T08:00:00Z",
        )
        self.assertEqual(err, "")
        assert doc is not None
        pt = doc.get("planned_titles")
        self.assertIsInstance(pt, dict)
        self.assertEqual(len(pt), 31)
        self.assertNotIn("not-a-date", pt)
        self.assertNotIn("2027-01-01", pt)
        self.assertEqual(len(pt["2026-12-20"]), 140)



    def test_approve_card_auto_staggers_paced_resource(self) -> None:
        from datetime import datetime, timezone
        from board.store import SQLiteBoardStore
        from core.octo_policy import action_version, validate_action
        from core.octo_store import OctoStore

        with tempfile.TemporaryDirectory() as tmp:
            st = OctoStore(db_path=str(pathlib.Path(tmp) / "octo.db"))
            bst = SQLiteBoardStore(core_store=st)
            now_s = "2026-12-18T10:00:00Z"
            cids = []
            for idx in (1, 2, 3):
                raw = {
                    "op": "mcp.call",
                    "params": {"server": "demo", "tool": "send", "arguments": {"id": idx}},
                    "action_class": 3,
                    "retry_mode": "no_auto_retry",
                    "idempotency_key": f"paced-{idx}",
                }
                can, err = validate_action(raw)
                self.assertIsNone(err)
                assert can is not None
                cid = f"c-paced-{idx}"
                st.set_doc(f"cards/{cid}", {
                    "title": f"Paced {idx}", "summary": "s", "source": "demo", "scope": "demo",
                    "action": can, "action_class": 3, "action_version": action_version(can),
                    "resource": "demo-cdp", "pacing_min_s": 90, "pacing_max_s": 180,
                    "status": "open", "created_at": now_s, "updated_at": now_s,
                })
                cids.append((cid, action_version(can)))
            r1 = bst.approve_card_tx(cids[0][0], expected_version=cids[0][1], user="owner", now_s=now_s, stops=set())
            r2 = bst.approve_card_tx(cids[1][0], expected_version=cids[1][1], user="owner", now_s=now_s, stops=set())
            r3 = bst.approve_card_tx(cids[2][0], expected_version=cids[2][1], user="owner", now_s=now_s, stops=set())
            self.assertEqual((r1[0], r2[0], r3[0]), (200, 200, 200))
            self.assertEqual(r1[1]["run_at"], now_s)
            t1 = datetime.fromisoformat(r1[1]["run_at"].replace("Z", "+00:00"))
            t2 = datetime.fromisoformat(r2[1]["run_at"].replace("Z", "+00:00"))
            t3 = datetime.fromisoformat(r3[1]["run_at"].replace("Z", "+00:00"))
            d12 = (t2 - t1).total_seconds()
            d23 = (t3 - t2).total_seconds()
            self.assertTrue(90 <= d12 <= 180, f"d12={d12}")
            self.assertTrue(90 <= d23 <= 180, f"d23={d23}")
            q2 = st.get_doc(f"queue/card-{cids[1][0]}")
            self.assertEqual(q2.get("resource"), "demo-cdp")



    def test_stale_running_anchor_clamps_to_now(self) -> None:
        from datetime import datetime
        from board.store import SQLiteBoardStore
        from core.octo_policy import action_version, validate_action
        from core.octo_store import OctoStore

        with tempfile.TemporaryDirectory() as tmp:
            st = OctoStore(db_path=str(pathlib.Path(tmp) / "octo.db"))
            bst = SQLiteBoardStore(core_store=st)
            st.set_doc("queue/old-run", {
                "idempotency_key": "old-run", "type": "action", "status": "running",
                "resource": "demo-cdp", "run_at": "2026-12-18T09:00:00Z", "updated_at": "2026-12-18T09:01:00Z",
            })
            now_s = "2026-12-18T10:00:00Z"
            raw = {"op": "mcp.call", "params": {"server": "demo", "tool": "send", "arguments": {"id": 9}}, "action_class": 3, "retry_mode": "no_auto_retry", "idempotency_key": "paced-9"}
            can, _ = validate_action(raw)
            assert can is not None
            st.set_doc("cards/c-9", {
                "title": "Paced 9", "summary": "s", "source": "demo", "scope": "demo",
                "action": can, "action_class": 3, "action_version": action_version(can),
                "resource": "demo-cdp", "pacing_min_s": 90, "pacing_max_s": 180,
                "status": "open", "created_at": now_s, "updated_at": now_s,
            })
            code, body = bst.approve_card_tx("c-9", expected_version=action_version(can), user="owner", now_s=now_s, stops=set())
            self.assertEqual(code, 200)
            t_now = datetime.fromisoformat(now_s.replace("Z", "+00:00"))
            t_run = datetime.fromisoformat(body["run_at"].replace("Z", "+00:00"))
            delta = (t_run - t_now).total_seconds()
            self.assertTrue(90 <= delta <= 180, f"delta={delta}")

    def test_manifest_page_served_with_etag_and_csp(self) -> None:
        from board.app import BoardApp
        from board.store import SQLiteBoardStore
        from core.octo_store import OctoStore

        with tempfile.TemporaryDirectory() as tmp:
            st = OctoStore(db_path=str(pathlib.Path(tmp) / "octo.db"))
            app = BoardApp(SQLiteBoardStore(core_store=st), secret=b"test-secret")
            for path in ("/manifest", "/manifest/"):
                captured: dict[str, object] = {}

                def _sr(status: str, headers: list[tuple[str, str]]) -> None:
                    captured["status"] = status
                    captured["headers"] = dict(headers)

                body = b"".join(app({"REQUEST_METHOD": "GET", "PATH_INFO": path, "wsgi.url_scheme": "https", "HTTP_HOST": "example.test"}, _sr))
                self.assertEqual(captured["status"], "200 OK")
                hdrs = captured["headers"]
                assert isinstance(hdrs, dict)
                self.assertIn("text/html", hdrs.get("Content-Type", ""))
                self.assertIn("ETag", hdrs)
                self.assertIn("Content-Security-Policy", hdrs)
                self.assertIn(b"Octo<span class=\"dot\">.</span><span class=\"sub\">MANIFESTO</span>", body)

                # ETag 304 roundtrip
                captured2: dict[str, object] = {}

                def _sr2(status: str, headers: list[tuple[str, str]]) -> None:
                    captured2["status"] = status

                body2 = b"".join(app({
                    "REQUEST_METHOD": "GET", "PATH_INFO": path, "wsgi.url_scheme": "https",
                    "HTTP_HOST": "example.test", "HTTP_IF_NONE_MATCH": hdrs["ETag"],
                }, _sr2))
                self.assertEqual(captured2["status"], "304 Not Modified")
                self.assertEqual(body2, b"")

            # Authenticated GET / must keep Cache-Control: no-store and no ETag
            tok = app.sign_session("owner")
            captured_root: dict[str, object] = {}

            def _sr_root(status: str, headers: list[tuple[str, str]]) -> None:
                captured_root["status"] = status
                captured_root["headers"] = dict(headers)

            b"".join(app({
                "REQUEST_METHOD": "GET", "PATH_INFO": "/", "wsgi.url_scheme": "https",
                "HTTP_HOST": "example.test", "HTTP_COOKIE": f"octo_sess={tok}",
            }, _sr_root))
            self.assertEqual(captured_root["status"], "200 OK")
            rhdrs = captured_root["headers"]
            assert isinstance(rhdrs, dict)
            self.assertEqual(rhdrs.get("Cache-Control"), "no-store")
            self.assertNotIn("ETag", rhdrs)

    def test_approve_replace_failed_queue_job_only_when_terminal(self) -> None:
        from board.store import SQLiteBoardStore
        from core.octo_store import OctoStore

        with tempfile.TemporaryDirectory() as tmp:
            st = OctoStore(db_path=str(pathlib.Path(tmp) / "octo.db"))
            bst = SQLiteBoardStore(core_store=st)
            now_s = "2026-12-20T14:00:00Z"
            raw = {"op": "mcp.call", "params": {"server": "video-studio", "tool": "social_publish_post", "arguments": {"channel": "reddit"}}, "action_class": 3, "retry_mode": "no_auto_retry", "idempotency_key": "r-1"}
            can, _ = validate_action(raw)
            assert can is not None
            ver = action_version(can)
            st.set_doc("cards/r-1", {
                "title": "Reddit", "summary": "s", "source": "demo-social", "scope": "social",
                "action": can, "action_class": 3, "action_version": ver,
                "status": "open", "created_at": now_s, "updated_at": now_s,
            })
            # 1) Stale NEEDS_OWNER queue doc blocks default approve with structured info
            st.set_doc("queue/card-r-1", {
                "idempotency_key": "card-r-1", "type": "action", "status": "NEEDS_OWNER",
                "reason": "browser_session_not_ready:reddit", "run_at": "2026-12-20T13:40:00Z",
            })
            code, body = bst.approve_card_tx("r-1", expected_version=ver, user="owner", now_s=now_s, stops=set())
            self.assertEqual(code, 409)
            self.assertEqual(body["error"], "queue_job_exists")
            self.assertTrue(body["can_replace"])
            self.assertEqual(body["existing_status"], "NEEDS_OWNER")
            # 2) Explicit replace_failed=True replaces NEEDS_OWNER cleanly
            code2, body2 = bst.approve_card_tx("r-1", expected_version=ver, user="owner", now_s=now_s, stops=set(), replace_failed=True)
            self.assertEqual(code2, 200)
            self.assertTrue(body2["ok"])
            qdoc = st.get_doc("queue/card-r-1")
            assert qdoc is not None
            self.assertEqual(qdoc["status"], "queued")
            # 3) Active pending/GREEN queue doc MUST NOT be replaced even with replace_failed=True
            st.update_doc("cards/r-1", {"status": "open"})
            code3, body3 = bst.approve_card_tx("r-1", expected_version=ver, user="owner", now_s=now_s, stops=set(), replace_failed=True)
            self.assertEqual(code3, 409)
            self.assertEqual(body3["error"], "queue_job_exists")
            self.assertFalse(body3["can_replace"])

    def test_reschedule_open_and_planned_cards_and_reject_in_flight(self) -> None:
        from board.store import SQLiteBoardStore
        from core.octo_store import OctoStore

        with tempfile.TemporaryDirectory() as tmp:
            st = OctoStore(db_path=str(pathlib.Path(tmp) / "octo.db"))
            bst = SQLiteBoardStore(core_store=st)
            now_s = "2026-12-20T14:00:00Z"
            raw = {"op": "mcp.call", "params": {"server": "video-studio", "tool": "social_publish_post", "arguments": {"channel": "reddit"}}, "action_class": 3, "retry_mode": "no_auto_retry", "idempotency_key": "r-2"}
            can, _ = validate_action(raw)
            assert can is not None
            ver = action_version(can)
            st.set_doc("cards/r-2", {
                "title": "Reddit 2", "summary": "s", "source": "demo-social", "scope": "social",
                "action": can, "action_class": 3, "action_version": ver,
                "status": "open", "created_at": now_s, "updated_at": now_s,
            })
            # Past timestamp rejected
            self.assertEqual(bst.reschedule_card_tx("r-2", run_after="2026-12-20T13:00:00Z", now_s=now_s, stops=set())[0], 400)
            # Scoped E-STOP (mcp:<server>) blocks reschedule fail-closed
            self.assertEqual(bst.reschedule_card_tx("r-2", run_after="2026-12-21T08:00:00Z", now_s=now_s, stops={"mcp:video-studio"})[0], 423)
            # Open card rescheduled without approving
            c1, b1 = bst.reschedule_card_tx("r-2", run_after="2026-12-21T08:00:00Z", now_s=now_s, stops=set())
            self.assertEqual(c1, 200)
            self.assertEqual(b1["run_after"], "2026-12-21T08:00:00Z")
            self.assertEqual(st.get_doc("cards/r-2")["status"], "open")
            # Approve for that future slot, then reschedule both card and pending queue job
            self.assertEqual(bst.approve_card_tx("r-2", expected_version=ver, user="owner", now_s=now_s, stops=set())[0], 200)
            c2, _ = bst.reschedule_card_tx("r-2", run_after="2026-12-22T09:30:00Z", now_s=now_s, stops=set())
            self.assertEqual(c2, 200)
            self.assertEqual(st.get_doc("cards/r-2")["run_after"], "2026-12-22T09:30:00Z")
            self.assertEqual(st.get_doc("queue/card-r-2")["run_at"], "2026-12-22T09:30:00Z")
            # Once in_flight, rescheduling must be rejected
            st.update_doc("queue/card-r-2", {"in_flight": True})
            c3, b3 = bst.reschedule_card_tx("r-2", run_after="2026-12-23T09:30:00Z", now_s=now_s, stops=set())
            self.assertEqual(c3, 409)
            self.assertEqual(b3["error"], "card_already_running")

    def test_board_js_has_no_native_alert(self) -> None:
        js = (ROOT / "board" / "static" / "board.js").read_text(encoding="utf-8")
        self.assertNotIn("alert(", js)


if __name__ == "__main__":
    unittest.main()
