#!/usr/bin/env python3
"""Regression tests for stuck_goal re-carding when a card-note chat ends before the stuck goal is resolved."""
from __future__ import annotations

import ast
import pathlib
import sys
import unittest
from typing import Any

REPO = pathlib.Path(__file__).resolve().parents[1]


def _extract_finalize_helpers():
    src = (REPO / "core" / "octo-chat-daemon").read_text(encoding="utf-8")
    tree = ast.parse(src)
    ns: dict[str, Any] = {
        "Any": Any,
        "sys": sys,
        "now_iso": lambda: "2026-12-05T21:55:00Z",
    }
    wanted = {
        "_is_stuck_goal_unresolved",
        "_has_open_stuck_goal_card",
        "_ensure_stuck_goal_followup_card",
        "_finalize_card_note_outcome",
    }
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


class _FakeDB:
    def __init__(self):
        self.data: dict[str, dict[str, dict[str, Any]]] = {
            "meldungen": {},
            "queue": {},
            "goals": {},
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


if __name__ == "__main__":
    unittest.main()
