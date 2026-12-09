#!/usr/bin/env python3
"""Regression tests for Architecture v3 invariants (last_outcome, unified resolver, safe nudging, board KPI)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import pathlib
import sys
import unittest
from datetime import datetime, timezone
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT / "core") not in sys.path:
    sys.path.insert(0, str(ROOT / "core"))

import octo_kernel


def _load(name: str, rel: str):
    p = ROOT / rel
    loader = importlib.machinery.SourceFileLoader(name, str(p))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class FakeStore:
    def __init__(self, docs: dict[str, dict] | None = None):
        self.docs: dict[str, dict] = {k: dict(v) for k, v in (docs or {}).items()}
        self.notifies: list[tuple[str, str]] = []
        self.cards: dict[str, dict] = {}

    def list_col(self, col: str, *filters: str):
        pref = f"{col}/"
        out = []
        for path, doc in self.docs.items():
            if not path.startswith(pref):
                continue
            item = {"id": path[len(pref):], **doc}
            ok = True
            for f in filters:
                if "=" in f:
                    fk, fv = f.split("=", 1)
                    if str(item.get(fk) or "") != fv:
                        ok = False
                        break
            if ok:
                out.append(item)
        return out

    def get_doc(self, path: str):
        d = self.docs.get(path)
        return {"id": path.split("/", 1)[1], **d} if isinstance(d, dict) else None

    def set_doc(self, path: str, data: dict) -> bool:
        self.docs[path] = dict(data)
        return True

    def update_doc(self, path: str, data: dict) -> bool:
        cur = dict(self.docs.get(path) or {})
        cur.update(data)
        self.docs[path] = cur
        return True

    def delete_doc(self, path: str) -> bool:
        return self.docs.pop(path, None) is not None

    def notify(self, title: str, body: str) -> None:
        self.notifies.append((title, body))

    def post_card(self, card_id: str, card: dict, allow_alarm: bool = False) -> bool:
        self.cards[card_id] = dict(card)
        return True


class TestV3ArchitectureInvariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qw = _load("qw_v3", "core/octo-queue-worker")
        cls.ca = _load("ca_v3", "core/octo-card-actions")
        cls.bo = _load("bo_v3", "core/octo-brain-oversight")
        cls.af = _load("af_v3", "core/octo-goal-autofix")

    def test_periodic_preserves_last_outcome_across_requeue_and_keeps_red_visible(self):
        now_dt = datetime(2026, 12, 9, 14, 0, 0, tzinfo=timezone.utc)
        store = FakeStore({
            "queue/per-demo-slo": {
                "idempotency_key": "per-demo-slo", "job_key": "demo-slo", "scope": "demo",
                "status": "RED", "summary": "still broken", "priority": 1,
                "retry_mode": "safe_auto", "action_class": "self_heal",
                "updated_at": "2026-12-09T13:30:00Z",
            }
        })
        proc = self.qw.QueueProcessor(store, {"core": {}}, clock=lambda: now_dt)
        proc.enqueue_job({
            "idempotency_key": "per-demo-slo", "job_key": "demo-slo", "scope": "demo",
            "lane": "fast", "priority": 1, "retry_mode": "safe_auto", "action_class": "self_heal",
            "cmd": ["/bin/true"],
        })
        doc = store.get_doc("queue/per-demo-slo")
        self.assertEqual(doc["status"], "queued")
        self.assertEqual(doc["last_outcome"], "RED")
        self.assertEqual(doc["last_summary"], "still broken")
        self.assertEqual(octo_kernel.effective_periodic_status(doc), "RED")
        # Mid-requeue RED periodic MUST remain unresolved (prevents premature STUCK auto-close)
        self.assertTrue(octo_kernel.is_scope_unresolved([doc], "demo", now_dt=now_dt))
        # And publish_queue_status MUST keep fehler=1 while re-queued (no flicker to 0)
        self.assertTrue(proc.publish_queue_status())
        qs = store.get_doc("system/queue_status")
        self.assertEqual(qs["fehler"], 1)
        self.assertIn("per-demo-slo", qs["failed_ids"])

    def test_external_no_auto_retry_red_is_never_masked_by_newer_green(self):
        now_dt = datetime(2026, 12, 9, 14, 0, 0, tzinfo=timezone.utc)
        docs = [
            {
                "id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo",
                "status": "GREEN", "started_at": "2026-12-09T13:50:00Z",
            },
            {
                "id": "post-1", "job_key": "demo-publish", "scope": "demo",
                "status": "RED", "retry_mode": "no_auto_retry", "action_class": "external",
                "started_at": "2026-12-09T12:00:00Z", "updated_at": "2026-12-09T12:00:00Z",
            },
            {
                "id": "post-2", "job_key": "demo-publish", "scope": "demo",
                "status": "GREEN", "retry_mode": "no_auto_retry", "action_class": "external",
                "started_at": "2026-12-09T13:00:00Z", "updated_at": "2026-12-09T13:00:00Z",
            },
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(docs, "demo", now_dt=now_dt))
        brain_reds = self.bo.find_unresolved_reds(docs, now_dt, window_h=24)
        self.assertEqual([d["id"] for d in brain_reds], ["post-1"])

    def test_pruning_protects_newest_green_per_scope_and_job_key(self):
        now_dt = datetime(2026, 12, 20, 14, 0, 0, tzinfo=timezone.utc)
        docs = [
            # Newer terminal doc in same scope on job_key B
            {"id": "slot-b-2026-12-20-1200", "job_key": "job-b", "scope": "demo", "status": "GREEN", "updated_at": "2026-12-20T12:00:00Z"},
            # Older RED on job_key A + newer GREEN on job_key A (>48h old short-slot)
            {"id": "slot-a-2026-12-10-1000", "job_key": "job-a", "scope": "demo", "status": "RED", "retry_mode": "safe_auto", "action_class": "self_heal", "updated_at": "2026-12-10T10:00:00Z"},
            {"id": "slot-a-2026-12-10-1200", "job_key": "job-a", "scope": "demo", "status": "GREEN", "retry_mode": "safe_auto", "action_class": "self_heal", "updated_at": "2026-12-10T12:00:00Z"},
            {"id": "slot-a-2026-12-10-1100", "job_key": "job-a", "scope": "demo", "status": "GREEN", "retry_mode": "safe_auto", "action_class": "self_heal", "updated_at": "2026-12-10T11:00:00Z"},
        ]
        prunable, _ = octo_kernel.prunable_queue_doc_ids(docs, now_dt=now_dt, short_slot_retention_h=48)
        # Newest GREEN for (demo, job-a) MUST be protected so pruning never resurrects the old RED
        self.assertNotIn("slot-a-2026-12-10-1200", prunable)
        self.assertIn("slot-a-2026-12-10-1100", prunable)

    def test_worker_nudge_guards_needs_owner_pause_causal_loop_and_partial_rc1(self):
        now_dt = datetime(2026, 12, 9, 14, 0, 0, tzinfo=timezone.utc)
        per_spec = {
            "job_key": "demo-slo", "scope": "demo", "lane": "fast", "priority": 1,
            "retry_mode": "safe_auto", "action_class": "self_heal", "cmd": ["/bin/true"],
        }
        store = FakeStore({
            "queue/per-demo-slo": {
                "idempotency_key": "per-demo-slo", "job_key": "demo-slo", "scope": "demo",
                "status": "NEEDS_OWNER", "summary": "waiting", "updated_at": "2026-12-09T13:00:00Z",
            },
            "goals/demo": {"id": "demo", "scope": "demo", "enabled": True},
        })
        proc = self.qw.QueueProcessor(store, {"core": {"periodic_jobs": [per_spec], "allowed_cmd_prefixes": ["/bin/"]}}, clock=lambda: now_dt)

        # 1) Causal loop guard: passive follow-up spawned by per-demo-slo must NOT re-nudge NEEDS_OWNER
        passive_fup = {"id": "fup-1", "scope": "demo", "owner_approved": False, "ctx": {"created_by_periodic": "per-demo-slo"}}
        self.assertEqual(proc._nudge_slo_periodics([per_spec], stops=set(), source_job=passive_fup, explicit_nudge=False), [])

        # 2) Paused goal in goals/* -> MUST NOT nudge
        store.update_doc("goals/demo", {"enabled": False})
        self.assertEqual(proc._nudge_slo_periodics([per_spec], stops=set(), explicit_nudge=True), [])

        # 3) Scope stopped via stopps/* (pause_goal) -> MUST NOT nudge
        store.update_doc("goals/demo", {"enabled": True})
        self.assertEqual(proc._nudge_slo_periodics([per_spec], stops={"demo"}, explicit_nudge=True), [])

        # 4) Active explicit nudge (e.g. from card-actions partial batch rc=1) DOES nudge NEEDS_OWNER safely
        with mock.patch.object(proc, "_exec_cmd_with_heartbeat", return_value=(1, json.dumps({"outcome": "RED", "summary": "partial err", "nudge_scopes": ["demo"]}), "")):
            job = {"id": "per-card-actions", "job_key": "card-actions", "scope": "all", "lane": "fast", "priority": 1, "retry_mode": "safe_auto", "action_class": "self_heal", "cmd": ["/bin/true"]}
            res = proc.execute_job(job, "fast")
        self.assertEqual(res, "RETRY")
        per_doc = store.get_doc("queue/per-demo-slo")
        self.assertEqual(per_doc["status"], "queued")
        self.assertEqual(per_doc["last_outcome"], "NEEDS_OWNER")

    def test_canonical_per_protected_from_card_ack_and_card_outcome(self):
        store = FakeStore({
            "queue/per-demo-slo": {"id": "per-demo-slo", "status": "RED", "scope": "demo", "job_key": "demo-slo"},
        })
        # apply_card_outcome reject must NEVER flip per-* to GREEN
        self.assertEqual(self.qw.apply_card_outcome(store, store.get_doc("queue/per-demo-slo"), "reject"), "PER_PROTECTED")
        self.assertEqual(store.get_doc("queue/per-demo-slo")["status"], "RED")

        # acknowledge_queue_failures must ignore per-* IDs
        with mock.patch.object(self.ca, "tafel") as mock_tafel:
            res = self.ca.acknowledge_queue_failures({"id": "alert-1", "ack_queue_ids": ["per-demo-slo"]}, "quittieren")
            self.assertIsNone(res)
            mock_tafel.assert_not_called()

    def test_board_core_excludes_goal_rows_from_err_timers(self):
        js = (ROOT / "board" / "static" / "board-core.js").read_text(encoding="utf-8")
        self.assertIn('e.status === "fehler" && e.typ !== "goal"', js)

    def test_requeued_periodic_uses_last_outcome_at_no_time_travel(self):
        """Blocker #1: re-queued per-* must NOT time-travel stale GREEN over newer RED or pre-fix RED past autofix_applied."""
        now_dt = datetime(2026, 12, 9, 13, 10, 0, tzinfo=timezone.utc)
        # Case A: stale GREEN at 12:00 re-queued at 13:00 MUST NOT mask a 12:30 sibling RED
        per_green = {
            "id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo",
            "status": "queued", "run_at": "2026-12-09T13:00:00Z", "updated_at": "2026-12-09T13:00:00Z",
            "last_outcome": "GREEN", "last_outcome_at": "2026-12-09T12:00:00Z",
        }
        sib_red = {
            "id": "recheck-demo-1230", "job_key": "demo-slo", "scope": "demo",
            "status": "RED", "started_at": "2026-12-09T12:30:00Z", "updated_at": "2026-12-09T12:30:00Z",
        }
        self.assertEqual([d["id"] for d in octo_kernel.active_red_jobs([sib_red], resolved_docs=[per_green], now_dt=now_dt)], ["recheck-demo-1230"])
        self.assertTrue(octo_kernel.is_scope_unresolved([per_green, sib_red], "demo", now_dt=now_dt))
        self.assertEqual([d["id"] for d in octo_kernel.unresolved_group_reds([per_green, sib_red], now_dt=now_dt)], ["recheck-demo-1230"])

        # Case B: pre-fix RED (13:00) nudged after autofix_applied (13:05:00) at 13:05:01 MUST NOT trigger duplicate autofix
        per_red = {
            "id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo",
            "status": "queued", "run_at": "2026-12-09T13:05:01Z", "updated_at": "2026-12-09T13:05:01Z",
            "last_outcome": "RED", "last_outcome_at": "2026-12-09T13:00:00Z", "last_summary": "pre-fix failure",
        }
        applied = {
            "id": "autofix-demo-1305", "job_key": "goal-autofix", "type": "goal_autofix", "scope": "demo",
            "status": "GREEN", "summary": "autofix_applied:abc1234", "updated_at": "2026-12-09T13:05:00Z",
        }
        with mock.patch.object(self.af, "is_valid_goal_scope", return_value=True):
            reds = self.af.find_hard_red_goals([per_red, applied], now_dt, repo_dir=ROOT, window_h=24)
        self.assertEqual(reds, [])
        # Also rate-limit blocks while due nudged per-* is queued
        allowed, reason = self.af.check_autofix_rate_limits([per_red], scope="demo", self_id="", now_dt=datetime(2026, 12, 9, 13, 5, 2, tzinfo=timezone.utc))
        self.assertFalse(allowed)
        self.assertIn("scope_job_in_flight:demo:per-demo-slo", reason)

    def test_nudge_refreshes_live_stops_and_honors_doc_id_mismatch_pause_and_goal_paused_token(self):
        """Blocker #2: worker must refresh stopps/* post-exec, honor goals/* where doc_id != scope, and card-actions must ignore goal_paused:."""
        now_dt = datetime(2026, 12, 9, 14, 0, 0, tzinfo=timezone.utc)
        per_spec = {
            "job_key": "demo-slo", "scope": "demo", "lane": "fast", "priority": 1,
            "retry_mode": "safe_auto", "action_class": "self_heal", "cmd": ["/bin/true"],
        }
        store = FakeStore({
            "queue/per-demo-slo": {
                "idempotency_key": "per-demo-slo", "job_key": "demo-slo", "scope": "demo",
                "status": "RED", "summary": "broken", "updated_at": "2026-12-09T13:00:00Z",
            },
            # Goal doc ID differs from scope and is paused
            "goals/g-custom-id": {"scope": "demo", "enabled": False},
        })
        proc = self.qw.QueueProcessor(store, {"core": {"periodic_jobs": [per_spec], "allowed_cmd_prefixes": ["/bin/"]}}, clock=lambda: now_dt)
        self.assertEqual(proc._nudge_slo_periodics([per_spec], explicit_nudge=True), [])

        # Unpause goal, then write stopps/demo DURING command execution -> stale pre-exec stops must NOT bypass NOT-AUS
        store.update_doc("goals/g-custom-id", {"enabled": True})
        def _exec_and_activate_stop(job, lane):
            store.set_doc("stopps/demo", {"aktiv": True, "scope": "demo"})
            return 0, json.dumps({"outcome": "GREEN", "summary": "done", "nudge_scopes": ["demo"]}), ""
        with mock.patch.object(proc, "_exec_cmd_with_heartbeat", side_effect=_exec_and_activate_stop):
            job = {"id": "per-card-actions", "job_key": "card-actions", "scope": "all", "lane": "fast", "priority": 1, "retry_mode": "safe_auto", "action_class": "self_heal", "cmd": ["/bin/true"]}
            self.assertEqual(proc.execute_job(job, "fast"), "GREEN")
        self.assertEqual(store.get_doc("queue/per-demo-slo")["status"], "RED")

        # card-actions must NOT emit nudge scope for goal_paused: or buffer_err:
        self.assertEqual(self.ca._sync_nudge_scope_for_card({"id": "c1", "scope": "demo"}, "goal_paused:demo;ack_queue->x"), "")
        self.assertEqual(self.ca._sync_nudge_scope_for_card({"id": "c2", "scope": "demo"}, "buffer_err:timeout"), "")

    def test_sibling_acknowledged_never_hides_earlier_unacked_external_red(self):
        """Blocker #3: acknowledging sibling post-2 must NOT hide earlier unacknowledged non-supersedable RED post-1."""
        now_dt = datetime(2026, 12, 9, 14, 0, 0, tzinfo=timezone.utc)
        docs = [
            {
                "id": "post-1", "job_key": "demo-publish", "scope": "demo",
                "status": "RED", "retry_mode": "no_auto_retry", "action_class": "external",
                "started_at": "2026-12-09T12:00:00Z", "updated_at": "2026-12-09T12:00:00Z",
            },
            {
                "id": "post-2", "job_key": "demo-publish", "scope": "demo",
                "status": "ACKNOWLEDGED", "retry_mode": "no_auto_retry", "action_class": "external",
                "started_at": "2026-12-09T13:00:00Z", "updated_at": "2026-12-09T13:00:00Z",
            },
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(docs, "demo", now_dt=now_dt))
        self.assertEqual([d["id"] for d in octo_kernel.unresolved_group_reds(docs, now_dt=now_dt)], ["post-1"])
        # Once post-1 itself is acknowledged, scope resolves cleanly
        docs[0]["status"] = "ACKNOWLEDGED"
        self.assertFalse(octo_kernel.is_scope_unresolved(docs, "demo", now_dt=now_dt))
        self.assertEqual(octo_kernel.unresolved_group_reds(docs, now_dt=now_dt), [])

    def test_needs_owner_and_recovered_sibling_never_mask_earlier_unacked_external_red(self):
        """Round 2 Blocker: NEEDS_OWNER or rec-recovered sibling must NOT mask earlier unacked external/no_auto_retry RED."""
        now_dt = datetime(2026, 12, 9, 14, 0, 0, tzinfo=timezone.utc)
        per_green = {
            "id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo",
            "status": "GREEN", "started_at": "2026-12-09T13:50:00Z", "updated_at": "2026-12-09T13:50:00Z",
        }
        post1_red = {
            "id": "post-1", "job_key": "demo-publish", "scope": "demo",
            "status": "RED", "retry_mode": "no_auto_retry", "action_class": "external",
            "started_at": "2026-12-09T12:00:00Z", "updated_at": "2026-12-09T12:00:00Z",
        }
        # Scenario A: post-1 (RED) -> post-2 (GREEN) -> post-3 (NEEDS_OWNER)
        docs_a = [
            per_green,
            dict(post1_red),
            {
                "id": "post-2", "job_key": "demo-publish", "scope": "demo",
                "status": "GREEN", "retry_mode": "no_auto_retry", "action_class": "external",
                "started_at": "2026-12-09T12:30:00Z", "updated_at": "2026-12-09T12:30:00Z",
            },
            {
                "id": "post-3", "job_key": "demo-publish", "scope": "demo",
                "status": "NEEDS_OWNER", "retry_mode": "no_auto_retry", "action_class": "external",
                "started_at": "2026-12-09T13:00:00Z", "updated_at": "2026-12-09T13:00:00Z",
            },
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(docs_a, "demo", now_dt=now_dt))
        self.assertEqual([d["id"] for d in octo_kernel.unresolved_group_reds(docs_a, now_dt=now_dt)], ["post-1"])

        # Scenario B: post-1 (RED) -> post-2 (RED recovered by rec-post-2-1 GREEN)
        docs_b = [
            per_green,
            dict(post1_red),
            {
                "id": "post-2", "job_key": "demo-publish", "scope": "demo",
                "status": "RED", "retry_mode": "no_auto_retry", "action_class": "external",
                "started_at": "2026-12-09T13:00:00Z", "updated_at": "2026-12-09T13:00:00Z",
            },
            {
                "id": "rec-post-2-1", "job_key": "demo-publish", "scope": "demo",
                "status": "GREEN", "started_at": "2026-12-09T13:05:00Z", "updated_at": "2026-12-09T13:05:00Z",
            },
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(docs_b, "demo", now_dt=now_dt))
        self.assertEqual([d["id"] for d in octo_kernel.unresolved_group_reds(docs_b, now_dt=now_dt)], ["post-1"])

        # Once post-1 itself is acknowledged, both scenarios resolve cleanly
        docs_a[1]["status"] = "ACKNOWLEDGED"
        docs_b[1]["status"] = "ACKNOWLEDGED"
        self.assertFalse(octo_kernel.is_scope_unresolved(docs_a, "demo", now_dt=now_dt))
        self.assertFalse(octo_kernel.is_scope_unresolved(docs_b, "demo", now_dt=now_dt))


if __name__ == "__main__":
    unittest.main()
