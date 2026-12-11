#!/usr/bin/env python3
"""Regression tests for stuck_goal re-carding when a card-note chat ends before the stuck goal is resolved."""
from __future__ import annotations

import ast
import importlib.machinery
import importlib.util
import json
import pathlib
import re
import sys
import unittest
from datetime import datetime, timezone
from typing import Any
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO / "core") not in sys.path:
    sys.path.insert(0, str(REPO / "core"))
import octo_kernel


def _extract_finalize_helpers():
    src = (REPO / "core" / "octo-chat-daemon").read_text(encoding="utf-8")
    tree = ast.parse(src)
    ns: dict[str, Any] = {
        "Any": Any,
        "re": re,
        "sys": sys,
        "octo_kernel": octo_kernel,
        "now_iso": lambda: "2026-12-05T21:55:00Z",
    }
    wanted = {"_finalize_card_note_outcome"}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            exec(compile(ast.Module(body=[node], type_ignores=[]), "octo-chat-daemon", "exec"), ns)
    return ns


class _FakeSnap:
    def __init__(self, doc_id: str, data: dict[str, Any] | None):
        self.id = doc_id
        self._data = data
        self.exists = data is not None

    def to_dict(self) -> dict[str, Any] | None:
        return dict(self._data) if self._data is not None else None


class _FakeDocRef:
    def __init__(self, col: dict[str, dict[str, Any]], doc_id: str):
        self._col = col
        self._id = doc_id

    def get(self) -> _FakeSnap:
        return _FakeSnap(self._id, self._col.get(self._id))

    def set(self, data: dict[str, Any]) -> None:
        self._col[self._id] = dict(data)

    def update(self, patch: dict[str, Any]) -> None:
        cur = self._col.setdefault(self._id, {})
        cur.update(patch)


class _FakeQuery:
    def __init__(self, col: dict[str, dict[str, Any]], field: str, value: Any):
        self._col = col
        self._field = field
        self._value = value

    def stream(self):
        return [
            _FakeSnap(doc_id, data)
            for doc_id, data in self._col.items()
            if data.get(self._field) == self._value
        ]


class _FakeCollection:
    def __init__(self, col: dict[str, dict[str, Any]]):
        self._col = col

    def document(self, doc_id: str) -> _FakeDocRef:
        return _FakeDocRef(self._col, doc_id)

    def where(self, field: str, op: str, value: Any) -> _FakeQuery:
        assert op == "=="
        return _FakeQuery(self._col, field, value)

    def stream(self):
        return [_FakeSnap(doc_id, data) for doc_id, data in self._col.items()]


class _FakeDB:
    def __init__(self):
        self.data: dict[str, dict[str, dict[str, Any]]] = {
            "meldungen": {},
            "queue": {},
            "goals": {},
            "stopps": {},
        }

    def collection(self, name: str) -> _FakeCollection:
        return _FakeCollection(self.data.setdefault(name, {}))


class TestStuckGoalRecard(unittest.TestCase):
    def setUp(self):
        self.ns = _extract_finalize_helpers()
        self.finalize = self.ns["_finalize_card_note_outcome"]

    def _seed_stuck_card(self, db: _FakeDB, *, card_id: str = "demo-stuck-card", scope: str = "demo-goal"):
        db.data["goals"][scope] = {"id": scope, "enabled": True}
        db.data["queue"][f"per-{scope}-slo"] = {"id": f"per-{scope}-slo", "scope": scope, "status": "NEEDS_OWNER"}
        db.data["queue"]["q-note-1"] = {"id": "q-note-1", "scope": scope, "status": "running"}
        db.data["meldungen"][card_id] = {
            "id": card_id,
            "arm": "Demo Arm",
            "thema": "Demo Goal overdue",
            "status": "erledigt",
            "no_dismiss": True,
            "stuck_goal": scope,
            "karte": {
                "typ": "text",
                "no_dismiss": True,
                "knoepfe": ["ja", "pause_goal"],
                "button_labels": {"ja": "▶ Starten", "pause_goal": "⏸ Pausieren"},
                "button_actions": {
                    "ja": {"type": "execute_plan", "arm": "Demo Arm", "task": "Do work"},
                    "pause_goal": {"type": "pause_goal", "scope": scope, "arm": "Demo Arm"},
                },
            },
        }

    def test_failed_or_cancelled_chat_posts_new_stuck_card(self):
        db = _FakeDB()
        self._seed_stuck_card(db)
        chat_doc = {
            "queue_job_id": "q-note-1",
            "card_id": "demo-stuck-card",
            "card_thema": "Demo Goal overdue",
            "arm": "Demo Arm",
            "thread_id": "note-q-note-1",
        }
        self.finalize(db, "note-q-note-1", chat_doc, "", "cancelled_by_user")

        self.assertEqual(db.data["queue"]["q-note-1"]["status"], "RED")
        self.assertIn("stuck-note-q-note-1", db.data["meldungen"])
        card = db.data["meldungen"]["stuck-note-q-note-1"]
        self.assertEqual(card["status"], "offen")
        self.assertTrue(card["no_dismiss"])
        self.assertEqual(card["stuck_goal"], "demo-goal")
        self.assertEqual(card["queue_job_id"], "")
        self.assertEqual(card["parent_queue_job_id"], "q-note-1")
        self.assertEqual(card["karte"]["knoepfe"], ["ja", "pause_goal"])
        self.assertIn("cancelled_by_user", card["karte"]["text"])

    def test_finished_readonly_chat_still_posts_new_stuck_card_when_unresolved(self):
        db = _FakeDB()
        self._seed_stuck_card(db)
        chat_doc = {
            "queue_job_id": "q-note-1",
            "card_id": "demo-stuck-card",
            "card_thema": "Demo Goal overdue",
            "arm": "Demo Arm",
            "thread_id": "note-q-note-2",
        }
        self.finalize(db, "note-q-note-2", chat_doc, "Live-Stand geprüft: Goal ist noch nicht behoben.", "")

        self.assertIn("stuck-note-q-note-2", db.data["meldungen"])
        card = db.data["meldungen"]["stuck-note-q-note-2"]
        self.assertEqual(card["status"], "offen")
        self.assertTrue(card["no_dismiss"])
        self.assertEqual(card["stuck_goal"], "demo-goal")
        self.assertIn("Live-Stand geprüft", card["karte"]["text"])

    def test_no_new_card_when_goal_is_already_green(self):
        db = _FakeDB()
        self._seed_stuck_card(db)
        db.data["queue"]["per-demo-goal-slo"]["status"] = "GREEN"
        db.data["queue"]["q-note-1"]["status"] = "GREEN"
        chat_doc = {
            "queue_job_id": "q-note-1",
            "card_id": "demo-stuck-card",
            "card_thema": "Demo Goal overdue",
            "arm": "Demo Arm",
        }
        self.finalize(db, "note-q-note-3", chat_doc, "Behoben.", "")
        self.assertNotIn("stuck-note-q-note-3", db.data["meldungen"])

    def test_no_new_card_when_goal_is_paused(self):
        db = _FakeDB()
        self._seed_stuck_card(db)
        db.data["goals"]["demo-goal"]["enabled"] = False
        chat_doc = {
            "queue_job_id": "q-note-1",
            "card_id": "demo-stuck-card",
            "card_thema": "Demo Goal overdue",
            "arm": "Demo Arm",
        }
        self.finalize(db, "note-q-note-4", chat_doc, "", "cancelled_by_user")
        self.assertNotIn("stuck-note-q-note-4", db.data["meldungen"])

    def test_no_duplicate_card_when_open_stuck_card_already_exists(self):
        db = _FakeDB()
        self._seed_stuck_card(db)
        db.data["meldungen"]["existing-open-stuck"] = {
            "id": "existing-open-stuck",
            "status": "offen",
            "stuck_goal": "demo-goal",
        }
        chat_doc = {
            "queue_job_id": "q-note-1",
            "card_id": "demo-stuck-card",
            "card_thema": "Demo Goal overdue",
            "arm": "Demo Arm",
        }
        self.finalize(db, "note-q-note-5", chat_doc, "Noch offen.", "")
        self.assertNotIn("stuck-note-q-note-5", db.data["meldungen"])

    def test_no_recard_when_green_goal_has_historical_needs_owner_subtasks_and_autofix(self):
        """Regression: routine 1-click NEEDS_OWNER subtasks & stale autofix docs must never re-open a GREEN goal."""
        db = _FakeDB()
        self._seed_stuck_card(db)
        db.data["queue"]["per-demo-goal-slo"] = {
            "id": "per-demo-goal-slo",
            "job_key": "demo-goal-slo",
            "scope": "demo-goal",
            "status": "GREEN",
            "updated_at": "2026-12-07T14:16:58Z",
        }
        db.data["queue"]["demo-weekly-card-2026-W50"] = {
            "id": "demo-weekly-card-2026-W50",
            "job_key": "demo-weekly-card",
            "scope": "demo-goal",
            "status": "NEEDS_OWNER",
            "updated_at": "2026-12-07T08:19:48Z",
        }
        db.data["queue"]["autofix-demo-goal-1"] = {
            "id": "autofix-demo-goal-1",
            "job_key": "goal-autofix",
            "type": "goal_autofix",
            "scope": "demo-goal",
            "status": "NEEDS_OWNER",
            "updated_at": "2026-12-07T12:30:51Z",
        }
        chat_doc = {
            "queue_job_id": "q-note-1",
            "card_id": "demo-stuck-card",
            "card_thema": "Demo Goal overdue",
            "arm": "Demo Arm",
        }
        self.finalize(db, "note-q-note-6", chat_doc, "Live-Stand geprüft: Goal ist GRÜN.", "")
        self.assertNotIn("stuck-note-q-note-6", db.data["meldungen"])

    def test_no_recard_when_cancelled_chat_note_turns_red_on_green_goal(self):
        """Regression: cancelling a card-note chat sets q-note-* to RED, which must not mark a GREEN goal STUCK."""
        db = _FakeDB()
        self._seed_stuck_card(db)
        db.data["queue"]["per-demo-goal-slo"]["status"] = "GREEN"
        chat_doc = {
            "queue_job_id": "q-note-1",
            "card_id": "demo-stuck-card",
            "card_thema": "Demo Goal overdue",
            "arm": "Demo Arm",
        }
        self.finalize(db, "note-q-note-7", chat_doc, "", "cancelled_by_user")
        self.assertEqual(db.data["queue"]["q-note-1"]["status"], "RED")
        self.assertNotIn("stuck-note-q-note-7", db.data["meldungen"])

    def test_no_recard_when_older_red_superseded_by_newer_green_same_job_key(self):
        """Regression: a newer GREEN run of the same job_key clears an older RED slot."""
        db = _FakeDB()
        self._seed_stuck_card(db)
        db.data["queue"]["per-demo-goal-slo"]["status"] = "GREEN"
        db.data["queue"]["pulse-s13"] = {
            "id": "pulse-s13",
            "job_key": "demo-pulse",
            "scope": "demo-goal",
            "status": "RED",
            "started_at": "2026-12-07T12:15:52Z",
        }
        db.data["queue"]["pulse-s17"] = {
            "id": "pulse-s17",
            "job_key": "demo-pulse",
            "scope": "demo-goal",
            "status": "GREEN",
            "started_at": "2026-12-07T16:00:10Z",
        }
        chat_doc = {
            "queue_job_id": "q-note-1",
            "card_id": "demo-stuck-card",
            "card_thema": "Demo Goal overdue",
            "arm": "Demo Arm",
        }
        self.finalize(db, "note-q-note-8", chat_doc, "Pulse s17 lief grün.", "")
        self.assertNotIn("stuck-note-q-note-8", db.data["meldungen"])

    def test_no_recard_when_stopped_via_stopps_not_aus(self):
        """Regression: Principle 7 — explicit scope-specific stopps/<scope> pauses STUCK re-carding."""
        db = _FakeDB()
        self._seed_stuck_card(db)
        db.data["stopps"]["demo-goal"] = {"id": "demo-goal", "scope": "demo-goal", "aktiv": True}
        chat_doc = {
            "queue_job_id": "q-note-1",
            "card_id": "demo-stuck-card",
            "card_thema": "Demo Goal overdue",
            "arm": "Demo Arm",
        }
        self.finalize(db, "note-q-note-9", chat_doc, "Pausiert.", "")
        self.assertNotIn("stuck-note-q-note-9", db.data["meldungen"])

    def test_global_not_aus_does_not_suppress_stuck_followup(self):
        """Regression: temporary global NOT-AUS (stopps/all) must NOT treat an unresolved goal as resolved."""
        db = _FakeDB()
        self._seed_stuck_card(db)
        db.data["stopps"]["all"] = {"id": "all", "scope": "all", "aktiv": True}
        chat_doc = {
            "queue_job_id": "q-note-1",
            "card_id": "demo-stuck-card",
            "card_thema": "Demo Goal overdue",
            "arm": "Demo Arm",
        }
        self.finalize(db, "note-q-note-9b", chat_doc, "Globaler Stop aktiv.", "")
        self.assertIn("stuck-note-q-note-9b", db.data["meldungen"])

    def test_unsafe_scope_does_not_traverse_firestore_goals_path(self):
        """Regression: path-like stuck_goal values must not call goals.document(unsafe_scope)."""
        db = _FakeDB()
        self._seed_stuck_card(db, scope="a/b")
        db.data["goals"]["a/b"] = {"id": "a/b", "enabled": False}
        chat_doc = {
            "queue_job_id": "q-note-1",
            "card_id": "demo-stuck-card",
            "card_thema": "Demo Goal overdue",
            "arm": "Demo Arm",
        }
        self.finalize(db, "note-q-note-9c", chat_doc, "Checked.", "")
        self.assertIn("stuck-note-q-note-9c", db.data["meldungen"])

    def test_recard_thema_does_not_stack_noch_offen_prefix(self):
        db = _FakeDB()
        self._seed_stuck_card(db)
        chat_doc = {
            "queue_job_id": "q-note-1",
            "card_id": "demo-stuck-card",
            "card_thema": "Noch offen (STUCK): Noch offen (STUCK): 🔴 Entscheidung nötig (demo-goal)",
            "arm": "Demo Arm",
        }
        self.finalize(db, "note-q-note-10", chat_doc, "Immer noch blockiert.", "")
        card = db.data["meldungen"]["stuck-note-q-note-10"]
        self.assertEqual(card["thema"], "Noch offen (STUCK): 🔴 Entscheidung nötig (demo-goal)")


class TestKernelIsScopeUnresolved(unittest.TestCase):
    def test_future_queued_slot_does_not_shadow_existing_red_subtask(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {"id": "pulse-s13", "job_key": "demo-pulse", "scope": "demo", "status": "RED", "started_at": "2026-12-07T12:15:00Z"},
            {"id": "pulse-s17", "job_key": "demo-pulse", "scope": "demo", "status": "queued", "run_at": "2026-12-07T16:00:00Z"},
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt))

    def test_periodic_slo_mid_tick_queued_or_running_stays_unresolved(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        for mid_state in ("queued", "running"):
            qdocs = [
                {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": mid_state, "run_at": "2026-12-07T14:30:00Z"},
            ]
            self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt))

    def test_green_recovery_job_clears_parent_red(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {"id": "pulse-s13", "job_key": "demo-pulse", "scope": "demo", "status": "RED", "started_at": "2026-12-07T12:15:00Z"},
            {"id": "rec-pulse-s13-1", "job_key": "demo-pulse", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T12:20:00Z"},
        ]
        self.assertFalse(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt))

    def test_stale_red_older_than_window_without_deadline_does_not_block_green_goal(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {"id": "old-pulse", "job_key": "demo-pulse", "scope": "demo", "status": "RED", "started_at": "2026-12-05T12:15:00Z"},
        ]
        self.assertFalse(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt, window_h=24))

    def test_deadline_red_stays_unresolved_even_when_started_at_exceeds_24h(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {
                "id": "post-deadline-1",
                "job_key": "demo-post",
                "scope": "demo",
                "status": "RED",
                "reason": "deadline_imminent",
                "deadline_at": "2026-12-07T15:00:00Z",
                "started_at": "2026-12-05T10:00:00Z",
                "updated_at": "2026-12-07T14:25:00Z",
            },
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt, window_h=24))

    def test_non_slo_periodic_recheck_needs_owner_stays_unresolved(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [
            {"id": "per-mail-triage", "job_key": "mail-triage", "scope": "mail-triage", "status": "RED", "started_at": "2026-12-07T13:00:00Z"},
            {"id": "recheck-mail-triage-1", "job_key": "mail-triage", "scope": "mail-triage", "status": "NEEDS_OWNER", "started_at": "2026-12-07T14:00:00Z"},
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "mail-triage", now_dt=now_dt))

    def test_in_flight_crash_needs_owner_stays_unresolved(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        for crash_doc in (
            {"id": "post-1", "job_key": "demo-post", "scope": "demo", "status": "NEEDS_OWNER", "reason": "lease_expired_in_flight", "started_at": "2026-12-07T14:00:00Z"},
            {"id": "post-2", "job_key": "demo-post", "scope": "demo", "status": "NEEDS_OWNER", "reason": "failed_in_flight:rc=1", "started_at": "2026-12-07T14:00:00Z"},
            {"id": "post-3", "job_key": "demo-post", "scope": "demo", "status": "NEEDS_OWNER", "in_flight": True, "started_at": "2026-12-07T14:00:00Z"},
        ):
            qdocs = [
                {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
                crash_doc,
            ]
            self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt))

    def test_zero_green_scope_with_only_needs_owner_subtask_fails_closed(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [
            {"id": "weekly-card-1", "job_key": "demo-card", "scope": "demo", "status": "NEEDS_OWNER", "started_at": "2026-12-07T14:00:00Z"},
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt))

    def test_chronic_flapping_aligned_with_goal_autofix_stays_unresolved(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {"id": "run-1", "job_key": "demo-sub", "scope": "demo", "status": "RED", "started_at": "2026-12-07T10:00:00Z"},
            {"id": "run-2", "job_key": "demo-sub", "scope": "demo", "status": "RED", "started_at": "2026-12-07T11:00:00Z"},
            {"id": "run-3", "job_key": "demo-sub", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T12:00:00Z"},
            {"id": "run-4", "job_key": "demo-sub", "scope": "demo", "status": "RED", "started_at": "2026-12-07T13:00:00Z"},
            {"id": "run-5", "job_key": "demo-sub", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:00:00Z"},
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt))

    def test_recent_failed_recovery_keeps_old_parent_red_unresolved(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {"id": "old-sub", "job_key": "demo-sub", "scope": "demo", "status": "RED", "started_at": "2026-12-05T10:00:00Z"},
            {"id": "rec-old-sub-1", "job_key": "demo-sub", "scope": "demo", "status": "RED", "started_at": "2026-12-07T13:00:00Z"},
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt))

    def test_global_stop_all_does_not_mark_scope_resolved(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [{"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "RED", "started_at": "2026-12-07T14:16:00Z"}]
        self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", stopps={"all"}, now_dt=now_dt))
        self.assertFalse(octo_kernel.is_scope_unresolved(qdocs, "demo", stopps={"demo"}, now_dt=now_dt))

    def test_multi_goal_docs_paused_only_when_all_matching_docs_disabled(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [{"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "RED", "started_at": "2026-12-07T14:16:00Z"}]
        mixed = [
            {"id": "goal-demo-old", "scope": "demo", "enabled": False},
            {"id": "goal-demo-new", "scope": "demo", "enabled": True},
        ]
        all_off = [
            {"id": "goal-demo-old", "scope": "demo", "enabled": False},
            {"id": "goal-demo-new", "scope": "demo", "paused": True},
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", goal_doc=mixed, now_dt=now_dt))
        self.assertFalse(octo_kernel.is_scope_unresolved(qdocs, "demo", goal_doc=all_off, now_dt=now_dt))

    def test_is_safe_doc_id_rejects_traversal_and_dots(self):
        for bad in ("", ".", "..", "../queue/x", "a/b", "foo..bar", "has space", " demo ", "a" * 129):
            self.assertFalse(octo_kernel.is_safe_doc_id(bad), bad)
        for good in (
            "stuck-demo-goal",
            "demo.goal_1",
            "weekly-thought-leadership-goal-slug-1",
            "stuck-note-" + "x" * 67,  # 78 chars, matching 80-char octo-chat-daemon follow_id
        ):
            self.assertTrue(octo_kernel.is_safe_doc_id(good), good)

    def test_autofix_applied_does_not_mask_unverified_red_subtask(self):
        """Principle 4: autofix_applied must never optimistically resolve a RED before a post-fix verification runs."""
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T10:00:00Z"},
            {"id": "sub-b-1", "job_key": "demo-sub-b", "scope": "demo", "status": "RED", "started_at": "2026-12-07T11:00:00Z"},
            {
                "id": "autofix-demo-1",
                "job_key": "goal-autofix",
                "type": "goal_autofix",
                "scope": "demo",
                "status": "GREEN",
                "summary": "autofix_applied:demo:abc1234",
                "updated_at": "2026-12-07T12:00:00Z",
            },
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt))

    def test_historical_autofix_applied_does_not_swallow_timestampless_red(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN"},
            {"id": "sub-no-ts", "job_key": "demo-sub", "scope": "demo", "status": "RED"},
            {
                "id": "autofix-demo-old",
                "job_key": "goal-autofix",
                "type": "goal_autofix",
                "scope": "demo",
                "status": "GREEN",
                "summary": "autofix_applied:demo:oldsha",
                "updated_at": "2026-11-01T12:00:00Z",
            },
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt))

    def test_rec_in_flight_crash_stays_unresolved_even_when_parent_old(self):
        """Principle 7: unacknowledged in_flight crash on rec-* recovery job must never auto-resolve."""
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        for rec_doc in (
            {"id": "rec-old-job-1", "scope": "demo", "status": "NEEDS_OWNER", "in_flight": True, "reason": "lease_expired_in_flight", "updated_at": "2026-12-07T13:30:00Z"},
            {"id": "rec-old-job-2", "scope": "demo", "status": "NEEDS_OWNER", "reason": "failed_in_flight:rc=1", "updated_at": "2026-12-07T13:30:00Z"},
        ):
            qdocs = [
                {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
                {"id": "old-job", "job_key": "demo-sub", "scope": "demo", "status": "RED", "started_at": "2026-12-04T10:00:00Z"},
                rec_doc,
            ]
            self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt))

    def test_overdue_deadline_on_needs_owner_stays_unresolved(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {
                "id": "card-deadline-missed",
                "job_key": "demo-card",
                "scope": "demo",
                "status": "NEEDS_OWNER",
                "deadline_at": "2026-12-07T12:00:00Z",
                "started_at": "2026-12-05T10:00:00Z",
            },
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt))

    def test_flapping_window_not_diluted_by_queued_or_running_and_handles_bad_ctx(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z", "ctx": "not-a-dict"},
            {"id": "recheck-demo-1", "job_key": "demo-slo", "scope": "demo", "status": "RED", "started_at": "2026-12-07T10:00:00Z"},
            {"id": "recheck-demo-2", "job_key": "demo-slo", "scope": "demo", "status": "RED", "started_at": "2026-12-07T11:00:00Z"},
            {"id": "recheck-demo-3", "job_key": "demo-slo", "scope": "demo", "status": "RED", "started_at": "2026-12-07T12:00:00Z"},
            {"id": "recheck-demo-q1", "job_key": "demo-slo", "scope": "demo", "status": "QUEUED", "started_at": "2026-12-07T12:30:00Z"},
            {"id": "recheck-demo-q2", "job_key": "demo-slo", "scope": "demo", "status": "RUNNING", "started_at": "2026-12-07T13:00:00Z"},
            {"id": "recheck-demo-4", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:00:00Z"},
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt))

    def test_cross_check_goal_autofix_ignores_q_note_red_and_respects_paused_goal(self):
        import tempfile

        loader = importlib.machinery.SourceFileLoader("octo_goal_autofix_xc", str(REPO / "core" / "octo-goal-autofix"))
        spec = importlib.util.spec_from_loader("octo_goal_autofix_xc", loader)
        assert spec is not None
        af_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(af_mod)

        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td) / "repo"
            (repo / "goals" / "demo-goal").mkdir(parents=True)
            qdocs_qnote = [
                {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo-goal", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
                {"id": "q-note-abc123", "type": "board_note_task", "scope": "demo-goal", "status": "RED", "started_at": "2026-12-07T14:20:00Z"},
            ]
            # Both octo-goal-autofix and octo_kernel agree: cancelled q-note-* RED on GREEN goal is NOT unresolved.
            self.assertEqual(af_mod.find_hard_red_goals(qdocs_qnote, now_dt, repo_dir=repo), [])
            self.assertFalse(octo_kernel.is_scope_unresolved(qdocs_qnote, "demo-goal", now_dt=now_dt))

            # Both agree when goal is disabled in goals/* (no stopps doc) -> run_watch must not re-card or enqueue autofix.
            qdocs_red = [
                {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo-goal", "status": "RED", "started_at": "2026-12-07T14:16:00Z"},
                {"id": "autofix-demo-1", "job_key": "goal-autofix", "type": "goal_autofix", "scope": "demo-goal", "status": "NEEDS_OWNER", "started_at": "2026-12-07T14:20:00Z"},
            ]
            class _PausedStore:
                def list_col(self, col, *filters):
                    if col == "queue":
                        return qdocs_red
                    if col == "goals":
                        return [{"id": "goal-demo-id", "scope": "demo-goal", "enabled": False}]
                    return []
            res = af_mod.run_watch(_PausedStore(), now_dt, repo_dir=repo)
            self.assertEqual(res["outcome"], "GREEN")
            self.assertNotIn("card", res)
            self.assertFalse(octo_kernel.is_scope_unresolved(qdocs_red, "demo-goal", goal_doc=[{"id": "goal-demo-id", "scope": "demo-goal", "enabled": False}], now_dt=now_dt))

            # Fail-closed when goals read fails in run_watch (must return RED, never fail open).
            class _GoalsErrStore:
                def list_col(self, col, *filters):
                    if col == "queue":
                        return qdocs_red
                    if col == "goals":
                        return None
                    return []
            res_err = af_mod.run_watch(_GoalsErrStore(), now_dt, repo_dir=repo)
            self.assertEqual(res_err["outcome"], "RED")

            # Fail-closed honest RED when stopps read fails in run_watch (never mask as GREEN/NOT-AUS).
            class _StoppsErrStore:
                def list_col(self, col, *filters):
                    if col == "queue":
                        return qdocs_red
                    if col == "stopps":
                        return None
                    return []
            res_stop_err = af_mod.run_watch(_StoppsErrStore(), now_dt, repo_dir=repo)
            self.assertEqual(res_stop_err["outcome"], "RED")
            self.assertEqual(res_stop_err["summary"], "firestore_read_failed")

    def test_in_flight_crash_and_missed_deadline_never_shadowed_by_newer_sibling(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        # 1) Unacked in_flight crash shadowed by newer GREEN sibling of same job_key -> still unresolved
        q_inflight = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {"id": "post-day1", "job_key": "demo-post", "scope": "demo", "status": "NEEDS_OWNER", "reason": "lease_expired_in_flight", "started_at": "2026-12-07T10:00:00Z"},
            {"id": "post-day2", "job_key": "demo-post", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:00:00Z"},
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(q_inflight, "demo", now_dt=now_dt))

        # 2) Missed deadline RED shadowed by newer routine NEEDS_OWNER sibling -> still unresolved
        q_dl_red = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {"id": "post-day1", "job_key": "demo-post", "scope": "demo", "status": "RED", "reason": "deadline_imminent", "deadline_at": "2026-12-06T12:00:00Z", "started_at": "2026-12-06T08:00:00Z"},
            {"id": "post-day2", "job_key": "demo-post", "scope": "demo", "status": "NEEDS_OWNER", "deadline_at": "2026-12-08T12:00:00Z", "started_at": "2026-12-07T14:00:00Z"},
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(q_dl_red, "demo", now_dt=now_dt))

        # 3) Overdue NEEDS_OWNER shadowed by newer GREEN sibling -> still unresolved
        q_dl_no = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {"id": "card-day1", "job_key": "demo-card", "scope": "demo", "status": "NEEDS_OWNER", "deadline_at": "2026-12-06T12:00:00Z", "started_at": "2026-12-06T08:00:00Z"},
            {"id": "card-day2", "job_key": "demo-card", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:00:00Z"},
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(q_dl_no, "demo", now_dt=now_dt))

        # 4) Recent RED hidden behind routine NEEDS_OWNER on same job_key -> still unresolved (Principle 3)
        q_red_hidden = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {"id": "sub-1", "job_key": "demo-sub", "scope": "demo", "status": "RED", "started_at": "2026-12-07T12:00:00Z"},
            {"id": "sub-2", "job_key": "demo-sub", "scope": "demo", "status": "NEEDS_OWNER", "started_at": "2026-12-07T14:00:00Z"},
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(q_red_hidden, "demo", now_dt=now_dt))

        # 5) rec-* overdue deadline / deadline RED -> still unresolved
        q_rec_dl = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {"id": "rec-old-1", "scope": "demo", "status": "NEEDS_OWNER", "deadline_at": "2026-12-06T12:00:00Z", "started_at": "2026-12-05T08:00:00Z"},
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(q_rec_dl, "demo", now_dt=now_dt))

        # 6) Overdue deadline on QUEUED or RUNNING real job or rec-* -> still unresolved (Principle 3)
        for st in ("queued", "running"):
            for overdue_doc in (
                {"id": f"starved-{st}", "job_key": "demo-sub", "scope": "demo", "status": st, "deadline_at": "2026-12-07T12:00:00Z"},
                {"id": f"rec-starved-{st}-1", "scope": "demo", "status": st, "deadline_at": "2026-12-07T12:00:00Z"},
            ):
                q_overdue = [
                    {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
                    overdue_doc,
                ]
                self.assertTrue(octo_kernel.is_scope_unresolved(q_overdue, "demo", now_dt=now_dt), (st, overdue_doc["id"]))

        # 7) Future deadline on QUEUED non-periodic job does NOT falsely mark GREEN goal unresolved
        q_future_dl = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {"id": "future-slot", "job_key": "demo-sub", "scope": "demo", "status": "queued", "deadline_at": "2026-12-08T12:00:00Z"},
        ]
        self.assertFalse(octo_kernel.is_scope_unresolved(q_future_dl, "demo", now_dt=now_dt))

        # 8) Benign reason with failed_in_flight in summary -> still detected as in_flight crash
        q_summary_if = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {"id": "post-if", "job_key": "demo-post", "scope": "demo", "status": "NEEDS_OWNER", "reason": "manual_review", "summary": "failed_in_flight:rc=1"},
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(q_summary_if, "demo", now_dt=now_dt))

    def test_autofix_applied_does_not_clear_pre_fix_chronic_flapping_without_post_fix_run(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        qdocs = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {"id": "run-1", "job_key": "demo-sub", "scope": "demo", "status": "RED", "started_at": "2026-12-07T10:00:00Z"},
            {"id": "run-2", "job_key": "demo-sub", "scope": "demo", "status": "RED", "started_at": "2026-12-07T11:00:00Z"},
            {"id": "run-3", "job_key": "demo-sub", "scope": "demo", "status": "RED", "started_at": "2026-12-07T12:00:00Z"},
            {"id": "run-4", "job_key": "demo-sub", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T12:10:00Z"},
            {"id": "autofix-demo-1", "job_key": "goal-autofix", "type": "goal_autofix", "scope": "demo", "status": "GREEN", "summary": "autofix_applied:demo:abc", "updated_at": "2026-12-07T12:30:00Z"},
        ]
        # 0 post-fix runs yet -> MUST remain unresolved (no optimistic repair mask)
        self.assertTrue(octo_kernel.is_scope_unresolved(qdocs, "demo", now_dt=now_dt))
        # After an actual post-fix GREEN run succeeds -> flapping clears cleanly
        qdocs_verified = qdocs + [
            {"id": "run-5", "job_key": "demo-sub", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T13:00:00Z"},
        ]
        self.assertFalse(octo_kernel.is_scope_unresolved(qdocs_verified, "demo", now_dt=now_dt))

    def test_goal_docs_paused_ignores_untagged_dicts_in_list_and_stale_green_rec(self):
        now_dt = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)
        # Untagged disabled dict in a list must NOT falsely pause an unrelated scope
        self.assertFalse(octo_kernel.goal_docs_paused([{"enabled": False}, {"id": "other", "scope": "other", "enabled": True}], "demo"))
        # Stale GREEN rec-* older than the failed parent re-run must NOT clear the newer RED
        q_stale_rec = [
            {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
            {"id": "slot-1", "job_key": "demo-sub", "scope": "demo", "status": "RED", "started_at": "2026-12-07T14:00:00Z"},
            {"id": "rec-slot-1-1", "scope": "demo", "status": "GREEN", "updated_at": "2026-12-07T12:00:00Z"},
        ]
        self.assertTrue(octo_kernel.is_scope_unresolved(q_stale_rec, "demo", now_dt=now_dt))


class TestAutoCloseResolvedStuckCards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        loader = importlib.machinery.SourceFileLoader("octo_card_actions_ac", str(REPO / "core" / "octo-card-actions"))
        spec = importlib.util.spec_from_loader("octo_card_actions_ac", loader)
        assert spec is not None
        cls.mod = importlib.util.module_from_spec(spec)
        loader.exec_module(cls.mod)

    def test_auto_closes_green_stuck_card_and_keeps_red_and_normal_cards_open(self):
        open_cards = [
            {"id": "stuck-green-goal", "status": "offen", "quelle": "goal-autofix", "stuck_goal": "green-goal"},
            {"id": "stuck-note-q-note-1", "status": "offen", "quelle": "card-note-stuck-followup", "stuck_goal": "green-goal"},
            {"id": "stuck-red-goal", "status": "offen", "quelle": "goal-autofix", "stuck_goal": "red-goal"},
            {"id": "weekly-card-W50", "status": "offen", "quelle": "demo-subtask", "stuck_goal": "green-goal"},
        ]
        by_id = {c["id"]: c for c in open_cards}
        queues = {
            "scope=green-goal": [
                {"id": "per-green-slo", "job_key": "green-slo", "scope": "green-goal", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"},
                {"id": "autofix-green-goal-1", "job_key": "goal-autofix", "type": "goal_autofix", "scope": "green-goal", "status": "NEEDS_OWNER"},
            ],
            "scope=red-goal": [
                {"id": "per-red-slo", "job_key": "red-slo", "scope": "red-goal", "status": "RED", "started_at": "2026-12-07T14:16:00Z"},
            ],
        }
        goals = [
            {"id": "goal-green-custom-id", "scope": "green-goal", "enabled": True},
            {"id": "goal-red-custom-id", "scope": "red-goal", "enabled": True},
        ]
        updates = []

        def fake_list_col(col, *filters, **kwargs):
            if col == "meldungen":
                return open_cards
            if col == "goals":
                return goals
            if col == "queue":
                return queues.get(filters[0], []) if filters else []
            return []

        def fake_tafel(*args):
            if args[0] == "get" and args[1].startswith("meldungen/"):
                cid = args[1].split("/", 1)[1]
                return (0, json.dumps(by_id[cid]), "")
            if args[0] == "update":
                updates.append((args[1], json.loads(args[2])))
                return (0, "", "")
            return (0, "", "")

        with mock.patch.object(self.mod, "list_col", side_effect=fake_list_col), \
             mock.patch.object(self.mod, "tafel", side_effect=fake_tafel), \
             mock.patch.object(self.mod, "active_stopps", return_value=set()), \
             mock.patch.object(self.mod, "log_feedback"):
            closed, errs = self.mod._auto_close_resolved_stuck_cards()

        self.assertEqual(errs, 0)
        self.assertEqual(closed, 2)
        updated_paths = [p for p, _ in updates]
        self.assertEqual(updated_paths, ["meldungen/stuck-green-goal", "meldungen/stuck-note-q-note-1"])
        for _, body in updates:
            self.assertEqual(body["status"], "erledigt")
            self.assertEqual(body["ergebnis"], "auto_resolved")
            self.assertIs(body["applied"], True)

    def test_aborts_fail_closed_on_global_not_aus_or_stopps_read_error(self):
        open_cards = [
            {"id": "stuck-red-goal", "status": "offen", "quelle": "goal-autofix", "stuck_goal": "red-goal"},
        ]
        updates = []
        with mock.patch.object(self.mod, "list_col", return_value=open_cards), \
             mock.patch.object(self.mod, "tafel", side_effect=lambda *a: (updates.append(a), (0, "{}", ""))[1]), \
             mock.patch.object(self.mod, "active_stopps", return_value={"all"}), \
             mock.patch.object(self.mod, "log_feedback"):
            closed, errs = self.mod._auto_close_resolved_stuck_cards()
        self.assertEqual((closed, errs), (0, 0))
        self.assertEqual(updates, [])

    def test_skips_unsafe_card_id_queue_read_error_and_toctou_race(self):
        open_cards = [
            {"id": "../queue/evil", "status": "offen", "quelle": "goal-autofix", "stuck_goal": "green-goal"},
            {"id": "stuck-err-goal", "status": "offen", "quelle": "goal-autofix", "stuck_goal": "err-goal"},
            {"id": "stuck-raced-goal", "status": "offen", "quelle": "goal-autofix", "stuck_goal": "green-goal"},
        ]
        updates = []

        def fake_list_col(col, *filters, **kwargs):
            if col == "meldungen":
                return open_cards
            if col == "goals":
                return []
            if col == "queue":
                if filters and filters[0] == "scope=err-goal":
                    return None
                return [{"id": "per-green-slo", "job_key": "green-slo", "scope": "green-goal", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"}]
            return []

        def fake_tafel(*args):
            if args[0] == "get" and args[1] == "meldungen/stuck-raced-goal":
                # Simulate owner having already clicked/commented before auto-close update.
                return (0, json.dumps({"id": "stuck-raced-goal", "status": "erledigt", "quelle": "goal-autofix", "stuck_goal": "green-goal", "ergebnis": "ja", "notiz": "Check bitte"}), "")
            if args[0] == "update":
                updates.append(args)
                return (0, "", "")
            return (0, "", "")

        with mock.patch.object(self.mod, "list_col", side_effect=fake_list_col), \
             mock.patch.object(self.mod, "tafel", side_effect=fake_tafel), \
             mock.patch.object(self.mod, "active_stopps", return_value=set()), \
             mock.patch.object(self.mod, "log_feedback"):
            closed, errs = self.mod._auto_close_resolved_stuck_cards()
        self.assertEqual((closed, errs), (0, 1))
        self.assertEqual(updates, [])

    def test_meldungen_read_error_returns_error_and_mid_tick_not_aus_stops_mutation(self):
        # 1) Firestore read failure on meldungen must report an error (never mask as 0 errors).
        with mock.patch.object(self.mod, "list_col", return_value=None), \
             mock.patch.object(self.mod, "log_feedback"):
            closed, errs = self.mod._auto_close_resolved_stuck_cards()
        self.assertEqual((closed, errs), (0, 1))

        # 2) Mid-tick global NOT-AUS activation before mutation must abort with 0 updates.
        long_cid = "stuck-note-" + "a" * 67  # 78 chars
        open_cards = [
            {"id": long_cid, "status": "offen", "quelle": "card-note-stuck-followup", "stuck_goal": "green-goal"},
        ]
        updates = []
        stopps_calls = []

        def fake_active_stopps(force_refresh=False):
            stopps_calls.append(force_refresh)
            return set() if len(stopps_calls) == 1 else {"all"}

        def fake_list_col(col, *filters, **kwargs):
            if col == "meldungen":
                return open_cards
            if col == "goals":
                return None  # Verify all_goals=None is handled safely too
            if col == "queue":
                return [{"id": "per-green-slo", "job_key": "green-slo", "scope": "green-goal", "status": "GREEN", "started_at": "2026-12-07T14:16:00Z"}]
            return []

        with mock.patch.object(self.mod, "list_col", side_effect=fake_list_col), \
             mock.patch.object(self.mod, "tafel", side_effect=lambda *a: (updates.append(a), (0, "{}", ""))[1]), \
             mock.patch.object(self.mod, "active_stopps", side_effect=fake_active_stopps), \
             mock.patch.object(self.mod, "log_feedback"):
            closed, errs = self.mod._auto_close_resolved_stuck_cards()
        self.assertEqual((closed, errs), (0, 0))
        self.assertEqual(updates, [])
        self.assertEqual(stopps_calls, [True, True])

    def test_auto_acks_obsolete_red_autofix_when_green_but_not_when_paused_or_in_flight(self):
        open_cards = [
            {"id": "stuck-green-goal", "status": "offen", "quelle": "goal-autofix", "stuck_goal": "green-goal"},
            {"id": "stuck-paused-goal", "status": "offen", "quelle": "goal-autofix", "stuck_goal": "paused-goal"},
        ]
        by_card = {c["id"]: c for c in open_cards}
        goals = [
            {"id": "green-goal", "scope": "green-goal", "enabled": True},
            {"id": "paused-goal", "scope": "paused-goal", "enabled": False},
        ]
        green_autofix_red = {
            "id": "autofix-green-goal-2026121016",
            "type": "goal_autofix",
            "scope": "green-goal",
            "status": "RED",
            "in_flight": False,
            "updated_at": "2026-12-10T16:22:45Z",
        }
        green_autofix_inflight = {
            "id": "autofix-green-goal-2026121017",
            "type": "goal_autofix",
            "scope": "green-goal",
            "status": "RED",
            "in_flight": True,
            "updated_at": "2026-12-10T17:00:00Z",
        }
        paused_autofix_red = {
            "id": "autofix-paused-goal-2026121016",
            "type": "goal_autofix",
            "scope": "paused-goal",
            "status": "RED",
            "in_flight": False,
            "updated_at": "2026-12-10T16:22:45Z",
        }
        queues = {
            "scope=green-goal": [
                {"id": "per-green-slo", "job_key": "green-slo", "scope": "green-goal", "status": "GREEN", "started_at": "2026-12-11T09:11:28Z"},
                green_autofix_red,
                green_autofix_inflight,
            ],
            "scope=paused-goal": [
                {"id": "per-paused-slo", "job_key": "paused-slo", "scope": "paused-goal", "status": "RED", "started_at": "2026-12-10T16:00:00Z"},
                paused_autofix_red,
            ],
        }
        q_by_id = {d["id"]: d for docs in queues.values() for d in docs}
        updates = []

        def fake_list_col(col, *filters, **kwargs):
            if col == "meldungen":
                return open_cards
            if col == "goals":
                return goals
            if col == "queue":
                return queues.get(filters[0], []) if filters else []
            return []

        def fake_tafel(*args):
            if args[0] == "get" and args[1].startswith("meldungen/"):
                return (0, json.dumps(by_card[args[1].split("/", 1)[1]]), "")
            if args[0] == "get" and args[1].startswith("queue/"):
                return (0, json.dumps(q_by_id[args[1].split("/", 1)[1]]), "")
            if args[0] == "update":
                updates.append((args[1], json.loads(args[2])))
                return (0, "", "")
            return (0, "", "")

        with mock.patch.object(self.mod, "list_col", side_effect=fake_list_col), \
             mock.patch.object(self.mod, "tafel", side_effect=fake_tafel), \
             mock.patch.object(self.mod, "active_stopps", return_value=set()), \
             mock.patch.object(self.mod, "log_feedback"):
            closed, errs = self.mod._auto_close_resolved_stuck_cards()

        self.assertEqual((closed, errs), (2, 0))
        updated_paths = [p for p, _ in updates]
        self.assertEqual(
            updated_paths,
            [
                "meldungen/stuck-green-goal",
                "queue/autofix-green-goal-2026121016",
                "meldungen/stuck-paused-goal",
            ],
        )
        ack_body = dict(updates)["queue/autofix-green-goal-2026121016"]
        self.assertEqual(ack_body["status"], "acknowledged")
        self.assertIs(ack_body["in_flight"], False)
        self.assertIn("stuck-green-goal", ack_body["resolved_note"])


if __name__ == "__main__":
    unittest.main()
