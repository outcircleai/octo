#!/usr/bin/env python3
"""Unit tests for Issue #33 (Runner-Agnostic Long-Term Semantic Memory) & Issue #34 (octo-store write deny)."""
from __future__ import annotations

import ast
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import re
import sys
import tempfile
import time
import unittest
from typing import Any, Optional
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO / "core") not in sys.path:
    sys.path.insert(0, str(REPO / "core"))

import octo_kernel  # noqa: E402


def _load_script(name: str, rel_path: str):
    path = REPO / rel_path
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _extract_chat_daemon_helpers(persona_file: pathlib.Path, style_file: pathlib.Path) -> dict[str, Any]:
    src = (REPO / "core" / "octo-chat-daemon").read_text(encoding="utf-8")
    tree = ast.parse(src)
    ns: dict[str, Any] = {
        "os": os,
        "re": re,
        "json": json,
        "sys": sys,
        "time": time,
        "pathlib": pathlib,
        "Any": Any,
        "Optional": Optional,
        "firestore": mock.MagicMock(),
        "__file__": str(REPO / "core" / "octo-chat-daemon"),
        "HOME": pathlib.Path.home(),
        "PERSONA_FILE": persona_file,
        "STYLE_GUIDE_FILE": style_file,
        "PRIVATE_HOOKS": None,
        "ENABLED_MODULES": [],
        "now_iso": lambda: "2026-12-09T18:00:00Z",
    }
    wanted_assigns = {"CARD_NOTE_SANDBOX_HINT"}
    wanted_funcs = {
        "_load_octo_kernel",
        "load_memory_index",
        "build_prompt",
        "propose_memory_update_card",
    }
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id in wanted_assigns:
                    exec(compile(ast.Module(body=[node], type_ignores=[]), "<chat-daemon>", "exec"), ns)
        elif isinstance(node, ast.FunctionDef) and node.name in wanted_funcs:
            exec(compile(ast.Module(body=[node], type_ignores=[]), "<chat-daemon>", "exec"), ns)
    ns["_src"] = src
    return ns


class _FakeSnap:
    def __init__(self, doc_id: str, data: Optional[dict[str, Any]]):
        self.id = doc_id
        self._data = data
        self.exists = data is not None

    def to_dict(self) -> dict[str, Any]:
        return dict(self._data or {})


class _FakeDocRef:
    def __init__(self, store: dict[str, dict[str, Any]], col: str, doc_id: str):
        self._store = store
        self._col = col
        self._doc_id = doc_id

    def get(self) -> _FakeSnap:
        return _FakeSnap(self._doc_id, self._store.get(f"{self._col}/{self._doc_id}"))

    def set(self, data: dict[str, Any]) -> None:
        self._store[f"{self._col}/{self._doc_id}"] = json.loads(json.dumps(data))


class _FakeCollection:
    def __init__(self, store: dict[str, dict[str, Any]], col: str):
        self._store = store
        self._col = col

    def document(self, doc_id: str) -> _FakeDocRef:
        return _FakeDocRef(self._store, self._col, doc_id)

    def stream(self):
        prefix = f"{self._col}/"
        for k, v in list(self._store.items()):
            if k.startswith(prefix):
                yield _FakeSnap(k[len(prefix):], v)


class _FakeDB:
    def __init__(self, initial: Optional[dict[str, dict[str, Any]]] = None):
        self.store: dict[str, dict[str, Any]] = dict(initial or {})

    def collection(self, col: str) -> _FakeCollection:
        return _FakeCollection(self.store, col)


class TestSemanticMemoryKernel(unittest.TestCase):
    def test_validation_rejects_traversal_reserved_and_dots(self):
        self.assertTrue(octo_kernel.is_valid_memory_topic("projects"))
        self.assertTrue(octo_kernel.is_valid_memory_topic("client-ops-2"))
        for bad_topic in ("", "index", "readme", "../etc", "Projects", "a.b", "a/b", "-bad"):
            self.assertFalse(octo_kernel.is_valid_memory_topic(bad_topic), f"topic should fail: {bad_topic!r}")

        self.assertTrue(octo_kernel.is_valid_memory_key("primary_repo"))
        for bad_key in ("", "a.b", "a-b", "a/b", "Key", "..", "`bad`"):
            self.assertFalse(octo_kernel.is_valid_memory_key(bad_key), f"key should fail: {bad_key!r}")

    def test_extract_memory_ops_ignores_code_blocks_junk_and_enforces_cap(self):
        raw = (
            "Example in fenced block:\n"
            "```json\n"
            '<MEMORY>{"op":"set","topic":"projects","key":"ignored_fence","value":"nope"}</MEMORY>\n'
            "```\n"
            'Inline example `<MEMORY>{"op":"set","topic":"projects","key":"ignored_inline","value":"nope"}</MEMORY>`.\n'
            '<MEMORY>not valid json</MEMORY>\n'
            '<MEMORY>{"op":"replace","topic":"projects","key":"bad_op","value":"nope"}</MEMORY>\n'
            '<MEMORY>{"op":"set","topic":"../escape","key":"k1","value":"nope"}</MEMORY>\n'
            '<MEMORY>{"op":"set","topic":"projects","key":"dot.key","value":"nope"}</MEMORY>\n'
            '<MEMORY>{"op":"set","topic":"projects","key":"k1","value":"first"}</MEMORY>\n'
            '<MEMORY>{"op":"set","topic":"projects","key":"k1","value":"updated\\nline"}</MEMORY>\n'
            '<MEMORY>{"op":"delete","topic":"contacts","key":"old_vendor"}</MEMORY>\n'
            '<MEMORY>{"op":"set","topic":"ops","key":"k3","value":"v3"}</MEMORY>\n'
            '<MEMORY>{"op":"set","topic":"ops","key":"k4","value":"v4"}</MEMORY>\n'
            '<MEMORY>{"op":"set","topic":"ops","key":"k5","value":"v5"}</MEMORY>\n'
            '<MEMORY>{"op":"set","topic":"ops","key":"k6","value":"capped_out"}</MEMORY>\n'
        )
        ops = octo_kernel.extract_memory_ops(raw)
        self.assertEqual(len(ops), 5)
        self.assertEqual([(o["topic"], o["key"], o["op"], o["value"]) for o in ops], [
            ("projects", "k1", "set", "updated line"),
            ("contacts", "old_vendor", "delete", ""),
            ("ops", "k3", "set", "v3"),
            ("ops", "k4", "set", "v4"),
            ("ops", "k5", "set", "v5"),
        ])

        stripped = octo_kernel.strip_xml_tag(raw, "MEMORY")
        self.assertIn("ignored_fence", stripped)
        self.assertIn("ignored_inline", stripped)
        self.assertNotIn("capped_out", stripped)
        self.assertNotIn("updated\\nline", stripped)

    def test_backticks_inside_real_memory_value_preserved_and_tag_stripped(self):
        raw = (
            'Alles klar, ich merke mir das.\n'
            '<MEMORY>{"op":"set","topic":"ops","key":"verify_cmd","value":"Run `octo-verify` before push"}</MEMORY>\n'
            'Inline doc example: `<MEMORY>{"op":"set","topic":"ops","key":"doc_only","value":"keep"}</MEMORY>`'
        )
        ops = octo_kernel.extract_memory_ops(raw)
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["key"], "verify_cmd")
        self.assertEqual(ops[0]["value"], "Run `octo-verify` before push")

        stripped = octo_kernel.strip_xml_tag(raw, "MEMORY")
        self.assertIn("Alles klar, ich merke mir das.", stripped)
        self.assertNotIn("verify_cmd", stripped)
        self.assertIn("doc_only", stripped)

    def test_build_memory_index_deterministic_and_capped(self):
        docs = [
            {"id": "empty-topic", "summary": "skip me", "e_old": {"value": "", "deleted": True}},
            {"id": "zebra", "summary": "Zebra facts", "e_alpha": {"value": "one", "deleted": False}},
            {"id": "alpha", "summary": "Alpha facts", "e_k1": {"value": "v1", "deleted": False}},
        ]
        idx, digest = octo_kernel.build_memory_index(docs)
        self.assertTrue(digest)
        lines = idx.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("- alpha (1):"))
        self.assertTrue(lines[1].startswith("- zebra (1):"))

        many_docs = [
            {"id": f"topic-{i:02d}", "summary": f"Summary text for topic {i:02d}", "e_fact": {"value": "val", "deleted": False}}
            for i in range(50)
        ]
        capped, _ = octo_kernel.build_memory_index(many_docs, max_lines=5, max_bytes=400)
        self.assertLessEqual(len(capped.splitlines()), 5)
        self.assertLessEqual(len(capped.encode("utf-8")), 400)
        self.assertIn("weitere Topics", capped)


class TestChatDaemonMemoryIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.persona = self.root / "persona.md"
        self.persona.write_text("You are Brain.\nHARTE GRENZEN: safe.\n", encoding="utf-8")
        self.style = self.root / "style.md"
        self.ns = _extract_chat_daemon_helpers(self.persona, self.style)

    def tearDown(self):
        self.tmp.cleanup()

    def test_dead_parse_existing_learned_rules_removed(self):
        self.assertNotIn("def _parse_existing_learned_rules", self.ns["_src"])

    def test_prompt_injection_fresh_vs_session_vs_readonly(self):
        build_prompt = self.ns["build_prompt"]
        fresh = build_prompt("Hallo", {}, has_session=False, att_paths=[], memory_index="- contacts (1): alice_role")
        self.assertIn("LANGZEITGEDÄCHTNIS (Tier-0 Index", fresh)
        self.assertIn("octo-store get memory/<topic>", fresh)
        self.assertIn("<MEMORY>", fresh)
        for token in ("Topic-Konvention", "`owner`", "`project-<slug>`", "`contacts`", "`infra`", "`decisions`", "Single Source of Truth"):
            self.assertIn(token, fresh)

        ro = build_prompt("Prüfe Karte", {}, has_session=False, att_paths=[], readonly=True, memory_index="- contacts (1): alice_role")
        self.assertIn("LANGZEITGEDÄCHTNIS (Tier-0 Index", ro)
        self.assertIn("keine `<DRAFT>`, `<CARD>`, `<LEARN>`, `<MEMORY>`", ro)
        self.assertNotIn("LANGZEITGEDÄCHTNIS (FAKTEN — STRENG GETRENNT", ro)
        self.assertNotIn("Topic-Konvention", ro)

        cont_same = build_prompt("Weiter", {}, has_session=True, att_paths=[], memory_delta="")
        self.assertNotIn("LANGZEITGEDÄCHTNIS", cont_same)
        self.assertNotIn("Topic-Konvention", cont_same)

        cont_delta = build_prompt("Weiter", {}, has_session=True, att_paths=[], memory_delta="- projects (1): app_url")
        self.assertIn("LANGZEITGEDÄCHTNIS AKTUALISIERT", cont_delta)
        self.assertIn("app_url", cont_delta)

    def test_propose_memory_update_card_bundles_ops_and_skips_noops(self):
        db = _FakeDB({
            "memory/projects": {
                "topic": "projects",
                "e_status": {"value": "paused", "deleted": False, "updated": "2026-12-01"},
            },
        })
        ops = [
            {"op": "set", "topic": "projects", "key": "status", "value": "paused", "summary": ""},  # no-op
            {"op": "set", "topic": "projects", "key": "repo", "value": "example/app", "summary": "Core projects"},
            {"op": "delete", "topic": "contacts", "key": "nonexistent", "value": "", "summary": ""},  # no-op
        ]
        note = self.ns["propose_memory_update_card"](db, ops, "chat-42", "Merke dir das Repo")
        self.assertIn("1-Klick-Karte angelegt", note)
        cards = [v for k, v in db.store.items() if k.startswith("meldungen/mem-")]
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card["quelle"], "chat-memory-proposal")
        self.assertEqual(card["karte"]["knoepfe"], ["ja", "verwerfen"])
        self.assertEqual(card["karte"]["proof"]["type"], "diff")
        self.assertIn("projects.repo = example/app", card["karte"]["proof"]["after"])
        self.assertIn("Firestore memory/*", card["karte"]["click_effect"])
        ja_ops = card["karte"]["button_actions"]["ja"]["ops"]
        self.assertEqual(len(ja_ops), 1)
        self.assertEqual(ja_ops[0]["base_hash"], octo_kernel.memory_entry_hash(None))


class TestCardActionsMemoryExecution(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = pathlib.Path(self.tmp.name)
        self.ca = _load_script("octo_card_actions_mem_test", "core/octo-card-actions")
        self.ca.LEDGER = octo_kernel.EffectLedger(self.ws / "ledger")
        self.ca.FEEDBACK_LOG = self.ws / "feedback.log"
        self.ca.AUTONOMY_FILE = self.ws / "autonomy.json"
        self.store: dict[str, dict[str, Any]] = {}
        self.stops: set[str] = set()

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_tafel(self, *args):
        cmd = args[0]
        if cmd == "get":
            path = args[1]
            if path in self.store:
                return 0, json.dumps(self.store[path]), ""
            return 1, "", "Error 404: NOT_FOUND"
        if cmd == "update":
            path, raw = args[1], json.loads(args[2])
            cur = dict(self.store.get(path) or {"id": path.split("/", 1)[1]})
            cur.update(raw)
            self.store[path] = cur
            return 0, "ok", ""
        return 0, "ok", ""

    def _fake_list_col(self, col: str, *filters, fail_none: bool = False):
        if col == "memory":
            return [dict(v, id=k.split("/", 1)[1]) for k, v in self.store.items() if k.startswith("memory/")]
        return []

    def _make_card(self, cid: str, ops: list[dict[str, Any]], notiz: str = "") -> dict[str, Any]:
        return {
            "id": cid,
            "arm": "Gedächtnis",
            "thema": "Gedächtnis aktualisieren",
            "status": "erledigt",
            "ergebnis": "ja",
            "notiz": notiz,
            "quelle": "chat-memory-proposal",
            "karte": {
                "typ": "memory",
                "knoepfe": ["ja", "verwerfen"],
                "button_actions": {
                    "ja": {"type": "memory_update", "chat_id": "chat-1", "ops": ops},
                    "verwerfen": {"type": "dismiss"},
                },
            },
        }

    def test_set_retry_idempotency_stale_base_and_a_b_a_reversal(self):
        self.store["memory/projects"] = {
            "id": "projects",
            "topic": "projects",
            "e_sibling": {"value": "keep_me", "deleted": False, "updated": "2026-12-01"},
        }
        absent_hash = octo_kernel.memory_entry_hash(None)
        card1 = self._make_card("mem-1", [
            {"op": "set", "topic": "projects", "key": "status", "value": "active", "summary": "Projects", "base_hash": absent_hash},
        ])
        with mock.patch.object(self.ca, "tafel", side_effect=self._fake_tafel), \
             mock.patch.object(self.ca, "list_col", side_effect=self._fake_list_col), \
             mock.patch.object(self.ca, "active_stopps", side_effect=lambda force_refresh=False: set(self.stops)):
            res1 = self.ca.apply_memory_update(card1, card1["karte"]["button_actions"]["ja"])
            self.assertEqual(res1, "memory_saved(1)")
            self.assertEqual(self.store["memory/projects"]["e_status"]["value"], "active")
            self.assertEqual(self.store["memory/projects"]["e_sibling"]["value"], "keep_me")

            # Retry of exact same card1 must be idempotent, not stale_base
            res_retry = self.ca.apply_memory_update(card1, card1["karte"]["button_actions"]["ja"])
            self.assertEqual(res_retry, "memory_already_applied(1)")

            # Conflicting older card2 with stale absent_hash must abort loudly without overwriting
            card2 = self._make_card("mem-2", [
                {"op": "set", "topic": "projects", "key": "status", "value": "stale_override", "summary": "", "base_hash": absent_hash},
            ])
            res_stale = self.ca.apply_memory_update(card2, card2["karte"]["button_actions"]["ja"])
            self.assertEqual(res_stale, "memory_aborted:stale_base(projects.status)")
            self.assertEqual(self.store["memory/projects"]["e_status"]["value"], "active")

            # A -> B -> A reversal across fresh cards succeeds cleanly
            h_active = octo_kernel.memory_entry_hash(self.store["memory/projects"]["e_status"])
            card3 = self._make_card("mem-3", [
                {"op": "set", "topic": "projects", "key": "status", "value": "paused", "summary": "", "base_hash": h_active},
            ])
            self.assertEqual(self.ca.apply_memory_update(card3, card3["karte"]["button_actions"]["ja"]), "memory_saved(1)")
            h_paused = octo_kernel.memory_entry_hash(self.store["memory/projects"]["e_status"])
            card4 = self._make_card("mem-4", [
                {"op": "set", "topic": "projects", "key": "status", "value": "active", "summary": "", "base_hash": h_paused},
            ])
            self.assertEqual(self.ca.apply_memory_update(card4, card4["karte"]["button_actions"]["ja"]), "memory_saved(1)")
            self.assertEqual(self.store["memory/projects"]["e_status"]["value"], "active")

            # Delete writes tombstone (never drops sibling keys)
            h_active2 = octo_kernel.memory_entry_hash(self.store["memory/projects"]["e_status"])
            card5 = self._make_card("mem-5", [
                {"op": "delete", "topic": "projects", "key": "status", "value": "", "summary": "", "base_hash": h_active2},
            ])
            self.assertEqual(self.ca.apply_memory_update(card5, card5["karte"]["button_actions"]["ja"]), "memory_saved(1)")
            self.assertTrue(self.store["memory/projects"]["e_status"]["deleted"])
            self.assertEqual(self.store["memory/projects"]["e_sibling"]["value"], "keep_me")

    def test_not_aus_blocks_memory_write_fail_closed(self):
        self.stops = {"memory"}
        card = self._make_card("mem-stop", [
            {"op": "set", "topic": "projects", "key": "k1", "value": "v1", "summary": "", "base_hash": octo_kernel.memory_entry_hash(None)},
        ])
        with mock.patch.object(self.ca, "tafel", side_effect=self._fake_tafel) as m_tafel, \
             mock.patch.object(self.ca, "active_stopps", side_effect=lambda force_refresh=False: set(self.stops)):
            res = self.ca.apply_memory_update(card, card["karte"]["button_actions"]["ja"])
            self.assertEqual(res, "blocked_not_aus")
            self.assertEqual(self.store, {})
            m_tafel.assert_not_called()

    def test_index_full_and_exclusions_from_autonomy_and_board_note(self):
        for i in range(octo_kernel.MAX_MEMORY_TOPICS):
            self.store[f"memory/t-{i:02d}"] = {
                "id": f"t-{i:02d}",
                "topic": f"t-{i:02d}",
                "e_k": {"value": "v", "deleted": False},
            }
        card_full = self._make_card("mem-full", [
            {"op": "set", "topic": "brand-new", "key": "k", "value": "v", "summary": "", "base_hash": octo_kernel.memory_entry_hash(None)},
        ], notiz="Bitte beachten")
        with mock.patch.object(self.ca, "tafel", side_effect=self._fake_tafel), \
             mock.patch.object(self.ca, "list_col", side_effect=self._fake_list_col), \
             mock.patch.object(self.ca, "active_stopps", side_effect=lambda force_refresh=False: set()), \
             mock.patch.object(self.ca, "update_autonomy") as m_auto, \
             mock.patch.object(self.ca, "enqueue_bus_task") as m_bus:
            res = self.ca.process_other_card(card_full)
            self.assertIn("memory_aborted:index_full", res)
            self.assertNotIn("memory/brand-new", self.store)
            m_auto.assert_not_called()
            m_bus.assert_not_called()

    def test_simultaneous_delete_and_set_at_topic_limit_succeeds(self):
        doc: dict[str, Any] = {"id": "ops", "topic": "ops"}
        for i in range(octo_kernel.MAX_MEMORY_ENTRIES_PER_TOPIC):
            doc[f"e_k{i:02d}"] = {"value": f"v{i}", "deleted": False}
        self.store["memory/ops"] = doc
        card = self._make_card("mem-swap", [
            {"op": "set", "topic": "ops", "key": "k_new", "value": "fresh", "summary": "", "base_hash": octo_kernel.memory_entry_hash(None)},
            {"op": "delete", "topic": "ops", "key": "k00", "value": "", "summary": "", "base_hash": octo_kernel.memory_entry_hash(doc["e_k00"])},
        ])
        with mock.patch.object(self.ca, "tafel", side_effect=self._fake_tafel), \
             mock.patch.object(self.ca, "list_col", side_effect=self._fake_list_col), \
             mock.patch.object(self.ca, "active_stopps", side_effect=lambda force_refresh=False: set()):
            res = self.ca.apply_memory_update(card, card["karte"]["button_actions"]["ja"])
            self.assertEqual(res, "memory_saved(2)")
            self.assertEqual(self.store["memory/ops"]["e_k_new"]["value"], "fresh")
            self.assertTrue(self.store["memory/ops"]["e_k00"]["deleted"])


class TestSetupRunnerHardening(unittest.TestCase):
    def test_ensure_agy_settings_denies_octo_store_writes(self):
        setup_mod = _load_script("octo_setup_hardening_test", "core/octo-setup")
        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            setup_mod._ensure_agy_settings(ws)
            for fname in ("deep-agy-settings.json", "queue-agy-settings.json"):
                cfg = json.loads((ws / fname).read_text(encoding="utf-8"))
                denies = set(cfg["permissions"]["deny"])
                for must_deny in (
                    "command(octo-store set)",
                    "command(octo-store update)",
                    "command(octo-store delete)",
                    "command(octo-store notify)",
                    "command(octo-store push-bild)",
                    "command(tafel set)",
                    "command(tafel update)",
                    "command(tafel delete)",
                ):
                    self.assertIn(must_deny, denies, f"{fname} missing deny {must_deny}")
                self.assertNotIn("command(octo-store)", denies, f"{fname} must allow read-only octo-store get/list")


if __name__ == "__main__":
    unittest.main()
