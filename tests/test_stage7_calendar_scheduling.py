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
        html_bytes = (ROOT / "board" / "static" / "board.html").read_bytes()
        self.assertIn(b'data-tab="calendar"', html_bytes)
        self.assertIn(b"/board-cal.js", html_bytes)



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


if __name__ == "__main__":
    unittest.main()
