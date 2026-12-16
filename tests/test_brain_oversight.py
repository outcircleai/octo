#!/usr/bin/env python3
"""Regression tests for Phase 4: Hybrid Read-Only Brain Oversight (ARCHITECTURE.md Principle 5)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import pathlib
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

REPO = pathlib.Path(__file__).resolve().parents[1]
BRAIN_PATH = REPO / "core" / "octo-brain-oversight"
WORKER_PATH = REPO / "core" / "octo-queue-worker"


def _load(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class FakeReadOnlyStore:
    def __init__(self, queue_docs: list[dict] | None, *, goals_docs: list[dict] | None = None):
        self.queue_docs = None if queue_docs is None else list(queue_docs)
        self.goals_docs = list(goals_docs or [])
        self.notifications: list[tuple[str, str]] = []

    def list_col(self, col: str, *filters: str):
        if col == "goals":
            return list(self.goals_docs)
        if col != "queue":
            return []
        return None if self.queue_docs is None else list(self.queue_docs)

    def notify(self, title: str, body: str) -> None:
        self.notifications.append((title, body))


class InMemoryWorkerStore:
    def __init__(self):
        self.cols: dict[str, dict[str, dict]] = {"queue": {}, "stopps": {}, "rules": {}, "meldungen": {}}
        self.notifications: list[tuple[str, str]] = []

    def list_col(self, col: str, *filters: str):
        docs = [dict(v, id=k) for k, v in self.cols.get(col, {}).items()]
        for flt in filters:
            if "=" in flt and not any(op in flt for op in (">=", "<=", ">", "<")):
                k, v = flt.split("=", 1)
                docs = [d for d in docs if str(d.get(k, "")) == v]
        return docs

    def get_doc(self, path: str):
        col, did = path.split("/", 1)
        d = self.cols.get(col, {}).get(did)
        return dict(d, id=did) if d is not None else None

    def set_doc(self, path: str, data: dict) -> bool:
        col, did = path.split("/", 1)
        self.cols.setdefault(col, {})[did] = dict(data)
        return True

    def update_doc(self, path: str, data: dict) -> bool:
        col, did = path.split("/", 1)
        self.cols.setdefault(col, {}).setdefault(did, {}).update(data)
        return True

    def notify(self, title: str, body: str) -> None:
        self.notifications.append((title, body))

    def post_card(self, card_id: str, card: dict, allow_alarm: bool = False) -> bool:
        self.set_doc(f"meldungen/{card_id}", card)
        return True


class TestBrainOversightPhase4(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.brain = _load("octo_brain_p4", BRAIN_PATH)
        cls.qw = _load("octo_qw_p4", WORKER_PATH)
        os.environ["OCTO_BRAIN_NO_LLM"] = "1"

    def test_strictly_read_only_static_gates(self):
        src = BRAIN_PATH.read_text(encoding="utf-8")
        self.assertIn('"deny": ["*"]', src)
        self.assertIn("--disable-slash-commands", src)
        self.assertIn("--sandbox", src)
        self.assertIn("<untrusted_queue_data>", src)
        for banned in ('"set",', '"update",', "set_doc", "update_doc", "write_text"):
            self.assertNotIn(banned, src, f"Brain oversight must be strictly read-only: found {banned}")

    def test_fail_closed_on_firestore_error(self):
        now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
        broken = FakeReadOnlyStore(None)
        self.assertEqual(self.brain.run_post_batch(broken, now, "brain-pb")["outcome"], "RED")
        self.assertEqual(
            self.brain.run_incident(broken, job_id="j1", scope="ops", priority=1, reason="x", self_id="b1", now_dt=now)["outcome"],
            "RED",
        )

    def test_post_batch_trigger_and_zero_noise_review(self):
        early = datetime(2026, 12, 3, 7, 30, tzinfo=timezone.utc)  # 08:30 Berlin
        res_early = self.brain.run_post_batch_trigger(early, post_batch_hour=10, tz_name="Europe/Berlin")
        self.assertEqual(res_early["outcome"], "GREEN")
        self.assertNotIn("follow_ups", res_early)

        late = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)  # 11:00 Berlin
        res_late = self.brain.run_post_batch_trigger(late, post_batch_hour=10, tz_name="Europe/Berlin")
        self.assertEqual(res_late["outcome"], "GREEN")
        self.assertEqual(len(res_late["follow_ups"]), 1)
        self.assertTrue(res_late["follow_ups"][0]["idempotency_key"].startswith("brain-post-batch-"))

        # Recovered RED (older RED + newer GREEN for same job_key) -> zero noise!
        store = FakeReadOnlyStore([
            {"id": "j1", "job_key": "sales-slo", "status": "RED", "scope": "sales-outreach", "updated_at": "2026-12-03T08:00:00Z"},
            {"id": "j2", "job_key": "sales-slo", "status": "GREEN", "scope": "sales-outreach", "updated_at": "2026-12-03T09:30:00Z"},
            {"id": "j3", "job_key": "mail-triage", "status": "NEEDS_OWNER", "scope": "mail-triage", "updated_at": "2026-12-03T09:45:00Z"},
        ])
        pb = self.brain.run_post_batch(store, late, "brain-post-batch-2026-12-03")
        self.assertEqual(pb["outcome"], "GREEN")
        self.assertFalse(pb.get("post_card", False))

        # Unresolved RED with newer queued doc of same job_key MUST NOT be masked!
        store_red = FakeReadOnlyStore([
            {"id": "j4", "job_key": "ops-slo", "status": "RED", "scope": "prod-ops", "priority": 1, "summary": "health 503", "updated_at": "2026-12-03T09:00:00Z"},
            {"id": "j5", "job_key": "ops-slo", "status": "queued", "scope": "prod-ops", "priority": 1, "updated_at": "2026-12-03T09:55:00Z"},
        ])
        pb_red = self.brain.run_post_batch(store_red, late, "brain-post-batch-2026-12-03")
        self.assertEqual(pb_red["outcome"], "NEEDS_OWNER")
        self.assertTrue(pb_red["post_card"])
        self.assertEqual(pb_red["card"]["quelle"], "brain-oversight")
        self.assertEqual(pb_red["card"]["karte"]["knoepfe"], ["quittieren"])

    def test_rate_limits_from_queue_docs_and_prio0_exempt(self):
        now = datetime(2026, 12, 3, 14, 0, tzinfo=timezone.utc)
        # 1) Same scope within 6h -> blocked
        docs_6h = [
            {"id": "brain-red-ops-20261203-s1", "status": "NEEDS_OWNER", "scope": "prod-ops", "priority": 1,
             "summary": "incident_diagnosed:x", "updated_at": "2026-12-03T10:00:00Z"},
        ]
        res_block = self.brain.run_incident(
            FakeReadOnlyStore(docs_6h), job_id="j-ops", scope="prod-ops", priority=1, reason="fail", self_id="brain-self", now_dt=now
        )
        self.assertEqual(res_block["outcome"], "GREEN")
        self.assertIn("rate_limited_goal_6h", res_block["summary"])

        # 2) Same scope after >6h -> allowed
        later = now + timedelta(hours=3)  # 17:00 (>6h after 10:00)
        res_ok = self.brain.run_incident(
            FakeReadOnlyStore(docs_6h), job_id="j-ops", scope="prod-ops", priority=1, reason="fail", self_id="brain-self", now_dt=later
        )
        self.assertEqual(res_ok["outcome"], "NEEDS_OWNER")
        self.assertTrue(res_ok["post_card"])

        # 3) 5/day global cap -> 6th routine incident blocked
        docs_5 = [
            {"id": f"brain-red-g{i}-20261203-s1", "status": "NEEDS_OWNER", "scope": f"g{i}", "priority": 1,
             "summary": f"incident_diagnosed:j{i}", "updated_at": f"2026-12-03T0{i+1}:00:00Z"}
            for i in range(5)
        ]
        res_cap = self.brain.run_incident(
            FakeReadOnlyStore(docs_5), job_id="j-new", scope="fresh-goal", priority=1, reason="fail", self_id="brain-self", now_dt=now
        )
        self.assertEqual(res_cap["outcome"], "GREEN")
        self.assertEqual(res_cap["summary"], "rate_limited_daily_5")

        # 4) prio=0 exempt from BOTH 6h & 5/day caps (worker notifies by default; send_push=True notifies standalone)
        store_p0 = FakeReadOnlyStore(docs_5 + docs_6h)
        res_p0 = self.brain.run_incident(
            store_p0, job_id="p0-outage", scope="prod-ops", priority=0, reason="prod_down", self_id="brain-inc-p0-outage", now_dt=now, send_push=False
        )
        self.assertEqual(res_p0["outcome"], "NEEDS_OWNER")
        self.assertTrue(res_p0["post_card"])
        self.assertEqual(len(store_p0.notifications), 0)
        self.brain.run_incident(
            store_p0, job_id="p0-outage", scope="prod-ops", priority=0, reason="prod_down", self_id="brain-inc-p0-outage", now_dt=now, send_push=True
        )
        self.assertEqual(len(store_p0.notifications), 1)

    def test_worker_triggers_brain_on_hard_red_and_no_recursion(self):
        t0 = datetime(2026, 12, 3, 14, 0, tzinfo=timezone.utc)
        store = InMemoryWorkerStore()
        with tempfile.TemporaryDirectory() as td:
            red_script = pathlib.Path(td) / "red_job.py"
            red_script.write_text('#!/usr/bin/env python3\nimport json\nprint(json.dumps({"outcome":"RED","summary":"broken"}))\n')
            red_script.chmod(0o755)
            proc = self.qw.QueueProcessor(
                store,
                {"core": {"allowed_cmd_prefixes": [str(REPO / "core") + os.sep, td + os.sep], "brain_oversight_enabled": True}},
                clock=lambda: t0,
            )
            # Hard RED with unsanitized scope -> sanitized hourly key brain-red-ops-eu-2026120314
            proc.enqueue_job({
                "idempotency_key": "ops-check-1", "lane": "fast", "priority": 1,
                "retry_mode": "safe_auto", "action_class": "self_heal", "scope": "Ops / EU",
                "cmd": [str(red_script)],
            })
            self.assertEqual(proc.step_lane("fast"), "RED")
            self.assertIn("brain-red-ops-eu-2026120314", store.cols["queue"])

            # Brain job itself returning RED -> MUST NOT recurse!
            proc.enqueue_job({
                "idempotency_key": "brain-red-ops-eu-2026120314", "type": "brain_oversight", "lane": "fast", "priority": 1,
                "retry_mode": "safe_auto", "action_class": "self_heal", "scope": "ops-eu",
                "cmd": [str(red_script)],
            })
            before_keys = set(store.cols["queue"].keys())
            self.assertEqual(proc.step_lane("fast"), "RED")
            self.assertEqual(set(store.cols["queue"].keys()), before_keys)

    def test_universal_owner_layer_deduplicates_managed_stale_and_ephemeral_reds(self):
        now = datetime(2026, 12, 6, 10, 30, tzinfo=timezone.utc)
        docs = [
            # Managed goal RED (prio=2) -> skipped (goal-autofix owns this channel)
            {"id": "sales-hunt-1", "job_key": "sales-hunt", "status": "RED", "scope": "sales-outreach", "priority": 2, "updated_at": "2026-12-06T09:00:00Z"},
            # Ephemeral one-off chat failure -> skipped
            {"id": "chat-seo-1", "job_key": "chat-card", "status": "RED", "scope": "seo-aiseo", "priority": 2, "updated_at": "2026-12-05T21:45:00Z"},
            # Principle 3: sibling sub-stream RED MUST NOT be masked by a newer GREEN/NEEDS_OWNER in same scope!
            {"id": "supply-err-1", "job_key": "billing-supply", "status": "RED", "scope": "billing", "priority": 1, "updated_at": "2026-12-06T08:00:00Z"},
            {"id": "billing-review-1", "job_key": "billing-review", "status": "NEEDS_OWNER", "scope": "billing", "priority": 1, "updated_at": "2026-12-06T09:30:00Z"},
            # Scope already has an explicit STUCK card -> skipped
            {"id": "ops-red-1", "job_key": "ops-slo", "status": "RED", "scope": "custom-ops", "priority": 1, "updated_at": "2026-12-06T09:00:00Z"},
            # Watchman stays awake: goal_autofix RED itself MUST still surface!
            {"id": "autofix-sales-1", "job_key": "goal-autofix", "type": "goal_autofix", "status": "RED", "scope": "sales-outreach", "priority": 2, "updated_at": "2026-12-06T09:40:00Z"},
            # prio=0 urgent RED on managed goal -> MUST still surface!
            {"id": "p0-alert", "job_key": "p0-check", "status": "RED", "scope": "sales-outreach", "priority": 0, "summary": "chmod +x /var/opt/demo/run.sh rc=2", "updated_at": "2026-12-06T09:45:00Z"},
        ]
        reds = self.brain.find_unresolved_reds(
            docs, now, window_h=24, managed_scopes={"sales-outreach"}, stuck_scopes={"custom-ops"},
        )
        self.assertEqual([d["id"] for d in reds], ["p0-alert", "supply-err-1", "autofix-sales-1"])

        # run_post_batch formats in universal 3-block business language with jargon stripped
        pb = self.brain.run_post_batch(FakeReadOnlyStore(docs), now, "brain-post-batch-2026-12-06", managed_scopes={"sales-outreach"})
        self.assertEqual(pb["outcome"], "NEEDS_OWNER")
        txt = pb["card"]["karte"]["text"]
        self.assertIn("**Was fehlt fürs Geschäft", txt)
        self.assertIn("**Was bereits probiert wurde:**", txt)
        self.assertIn("**Deine 1-Klick-Entscheidung:**", txt)
        self.assertNotIn("chmod +x", txt)
        self.assertNotIn("rc=2", txt)
        self.assertNotIn("/var/opt/demo/run.sh", txt)

        # run_incident for managed goal (prio=1) delegates silently and does NOT consume rate-limit budget
        inc = self.brain.run_incident(
            FakeReadOnlyStore(docs), job_id="sales-hunt-1", scope="sales-outreach", priority=1,
            reason="rc=2", self_id="b-1", now_dt=now, managed_scopes={"sales-outreach"},
        )
        self.assertEqual(inc["outcome"], "GREEN")
        self.assertIn("delegated_to_goal_channel", inc["summary"])
        delegated_doc = {"id": "brain-red-sales-1", "status": "GREEN", "scope": "sales-outreach", "priority": 1, "summary": inc["summary"], "updated_at": "2026-12-06T10:00:00Z"}
        self.assertFalse(self.brain._is_counted_brain_run(delegated_doc, "b-2"))

    def test_post_batch_does_not_reescalate_diagnosed_or_acked_prio0_and_includes_trace(self):
        now = datetime(2026, 12, 7, 9, 10, tzinfo=timezone.utc)
        docs = [
            # Already escalated by brain-inc (NEEDS_OWNER) -> must NOT be re-escalated in post-batch
            {"id": "alarm-1", "job_key": "ops-alarm", "status": "RED", "scope": "demo-ops", "priority": 0,
             "summary": "ALARM: prod health failed (exit=1, e2e=0, findings=1)", "updated_at": "2026-12-07T07:25:00Z"},
            {"id": "brain-inc-alarm-1", "type": "brain_oversight", "status": "NEEDS_OWNER", "scope": "demo-ops", "priority": 0,
             "ctx": {"target_job_id": "alarm-1"}, "summary": "incident_diagnosed:alarm-1", "updated_at": "2026-12-07T07:25:20Z"},
            # Already tracked by an open card's ack_queue_ids -> must NOT be re-escalated even at prio=0
            {"id": "alarm-acked", "job_key": "ops-alarm-2", "status": "RED", "scope": "demo-ops", "priority": 0,
             "summary": "ALARM: already open", "updated_at": "2026-12-07T08:00:00Z"},
            # Failed brain-inc (status RED) -> MUST NOT hide the underlying incident!
            {"id": "alarm-fresh", "job_key": "ops-alarm-3", "status": "RED", "scope": "demo-ops", "priority": 0,
             "summary": "ALARM: fresh finding (exit=1, e2e=0, findings=1)", "updated_at": "2026-12-07T08:30:00Z"},
            {"id": "brain-inc-alarm-fresh", "type": "brain_oversight", "status": "RED", "scope": "demo-ops", "priority": 0,
             "ctx": {"target_job_id": "alarm-fresh"}, "summary": "firestore_read_failed", "updated_at": "2026-12-07T08:31:00Z"},
            # Recent context trace in same scope (e.g. autofix finding)
            {"id": "autofix-demo-ops-1", "job_key": "goal-autofix", "type": "goal_autofix", "status": "NEEDS_OWNER",
             "scope": "demo-ops", "priority": 2, "summary": "VORSCHLAG: Release ausrollen wegen Drift > 2d", "updated_at": "2026-12-07T08:35:00Z"},
        ]
        reds = self.brain.find_unresolved_reds(
            docs, now, window_h=24, managed_scopes={"demo-ops"}, stuck_scopes={"demo-ops"}, acked_job_ids={"alarm-acked"},
        )
        self.assertEqual([d["id"] for d in reds], ["alarm-fresh"])

        # Capture prompt sent by run_post_batch to verify scope trace + '=0' guardrail are present
        captured: list[str] = []
        orig_synth = self.brain.synthesize_diagnosis
        try:
            def _spy(prompt_text: str, fallback_text: str) -> str:
                captured.append(prompt_text)
                return fallback_text
            self.brain.synthesize_diagnosis = _spy
            pb = self.brain.run_post_batch(FakeReadOnlyStore(docs), now, "brain-post-batch-2026-12-07", managed_scopes={"demo-ops"})
            self.assertEqual(pb["outcome"], "NEEDS_OWNER")
        finally:
            self.brain.synthesize_diagnosis = orig_synth

        self.assertEqual(len(captured), 1)
        self.assertIn("Verlauf (demo-ops):", captured[0])
        self.assertIn("VORSCHLAG: Release ausrollen wegen Drift > 2d", captured[0])
        self.assertIn("'=0'", captured[0])

    def test_kpi_stagnation_watch_flags_green_theater_and_deduplicates_weekly(self):
        import octo_kernel as ok
        # 1) Kernel KPI extraction preserves kpi_last_changed_at on identical values and updates on change
        prev = {"kpi_current": 3, "kpi_target": 100, "kpi_unit": "clicks_28d", "kpi_last_changed_at": "2026-12-01T10:00:00Z"}
        same = ok.extract_kpi_fields({"kpi_current": 3, "kpi_target": 100, "kpi_unit": "clicks_28d"}, prev, "2026-12-10T10:00:00Z")
        self.assertEqual(same["kpi_last_changed_at"], "2026-12-01T10:00:00Z")
        moved = ok.extract_kpi_fields({"kpi_current": 5, "kpi_target": 100, "kpi_unit": "clicks_28d"}, prev, "2026-12-10T10:00:00Z")
        self.assertEqual(moved["kpi_last_changed_at"], "2026-12-10T10:00:00Z")
        merged = ok.merge_periodic_last_outcome("per-demo-slo", {"status": "queued"}, {**prev, "status": "GREEN", "summary": "ok", "updated_at": "2026-12-10T10:00:00Z"})
        self.assertEqual(merged["kpi_last_changed_at"], "2026-12-01T10:00:00Z")

        # 2) Post-batch detects active periodic GREEN goal stagnant >= 7d with kpi_current < kpi_target
        now = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
        docs = [
            {"id": "per-seo-slo", "status": "GREEN", "scope": "seo-growth", "kpi_current": 3, "kpi_target": 100,
             "kpi_unit": "clicks_28d", "kpi_last_changed_at": "2026-12-08T09:00:00Z", "updated_at": "2026-12-16T09:00:00Z", "summary": "3/100 clicks"},
            # Historical one-shot non-per-* job -> MUST be ignored even if old
            {"id": "oneshot-2026-12-01", "status": "GREEN", "scope": "historical-scope", "kpi_current": 1, "kpi_target": 10,
             "kpi_unit": "items", "kpi_last_changed_at": "2026-12-01T09:00:00Z", "updated_at": "2026-12-16T09:00:00Z", "summary": "old oneshot"},
            # Paused goal -> MUST be ignored
            {"id": "per-paused-slo", "status": "GREEN", "scope": "paused-goal", "kpi_current": 0, "kpi_target": 50,
             "kpi_unit": "leads", "kpi_last_changed_at": "2026-12-01T09:00:00Z", "updated_at": "2026-12-16T09:00:00Z", "summary": "0/50"},
            # Moving recently -> NOT stagnant
            {"id": "per-sales-slo", "status": "GREEN", "scope": "sales", "kpi_current": 40, "kpi_target": 200,
             "kpi_unit": "leads", "kpi_last_changed_at": "2026-12-14T09:00:00Z", "updated_at": "2026-12-16T09:00:00Z", "summary": "40/200 leads"},
            # Target already reached -> NOT stagnant
            {"id": "per-done-slo", "status": "GREEN", "scope": "done-goal", "kpi_current": 10, "kpi_target": 10,
             "kpi_unit": "posts", "kpi_last_changed_at": "2026-12-01T09:00:00Z", "updated_at": "2026-12-16T09:00:00Z", "summary": "10/10 posts"},
        ]
        goals = [{"id": "paused-goal", "scope": "paused-goal", "enabled": False}]
        pb = self.brain.run_post_batch(FakeReadOnlyStore(docs, goals_docs=goals), now, "brain-post-batch-2026-12-16", managed_scopes=set())
        self.assertEqual(pb["outcome"], "NEEDS_OWNER")
        self.assertTrue(pb["post_card"])
        self.assertEqual(pb["summary"], "stagnation_diagnosed:seo-growth")
        self.assertIn("seo-growth", pb["card"]["thema"])
        # Stagnation card MUST NOT include per-seo-slo in ack_queue_ids (must never mask subsequent hard RED!)
        self.assertEqual(pb["card"].get("ack_queue_ids"), ["brain-post-batch-2026-12-16"])

        # 3) Weekly deduplication: once flagged within 7d, stays clean (zero spam)
        docs_flagged = docs + [{
            "id": "brain-post-batch-2026-12-16", "type": "brain_oversight", "status": "NEEDS_OWNER",
            "scope": "brain", "summary": "stagnation_diagnosed:seo-growth", "updated_at": "2026-12-16T10:05:00Z",
        }]
        pb2 = self.brain.run_post_batch(FakeReadOnlyStore(docs_flagged, goals_docs=goals), now + timedelta(days=1), "brain-post-batch-2026-12-17", managed_scopes=set())
        self.assertEqual(pb2["outcome"], "GREEN")
        self.assertIn("post_batch_clean", pb2["summary"])


if __name__ == "__main__":
    unittest.main()
