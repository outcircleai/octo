#!/usr/bin/env python3
"""Regression tests for Issue #30:
1. card-note readonly prompt omits vm-chrome/write hints & injects workspace sandbox hint
2. card-note auto-denied retry helper & handler wiring
3. octo-store CLI missing-argument handling (exit 2 + usage, no IndexError) & help text
4. octo-mail search alias (positional & -q)
"""
from __future__ import annotations

import ast
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from typing import Any, Optional
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]


def _load(name: str, rel_path: str):
    path = REPO / rel_path
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _extract_chat_daemon_prompt_helpers(*, tmp_cfg_dir: pathlib.Path, persona_file: pathlib.Path, style_file: pathlib.Path):
    src = (REPO / "core" / "octo-chat-daemon").read_text(encoding="utf-8")
    tree = ast.parse(src)
    ns: dict[str, Any] = {
        "os": os,
        "re": re,
        "json": json,
        "sys": sys,
        "pathlib": pathlib,
        "Any": Any,
        "Optional": Optional,
        "__file__": str(REPO / "core" / "octo-chat-daemon"),
        "HOME": pathlib.Path.home(),
        "PERSONA_FILE": persona_file,
        "STYLE_GUIDE_FILE": style_file,
        "PRIVATE_HOOKS": None,
        "ENABLED_MODULES": {"meeting"},
    }
    wanted_assigns = {"CARD_NOTE_SANDBOX_HINT"}
    wanted_funcs = {"_is_readonly_auto_denied", "_append_readonly_retry_warning", "build_prompt"}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id in wanted_assigns:
                    exec(compile(ast.Module(body=[node], type_ignores=[]), "<chat-daemon>", "exec"), ns)
        elif isinstance(node, ast.FunctionDef) and node.name in wanted_funcs:
            exec(compile(ast.Module(body=[node], type_ignores=[]), "<chat-daemon>", "exec"), ns)
    return ns, src


class TestIssue30CardNotePromptAndRetry(unittest.TestCase):
    def test_build_prompt_readonly_omits_vm_chrome_and_write_hints_and_injects_sandbox_hint(self):
        with tempfile.TemporaryDirectory() as td:
            tdir = pathlib.Path(td)
            (tdir / "vm-chrome.token").write_text("dummy", encoding="utf-8")
            persona_file = tdir / "persona.md"
            persona_file.write_text("Du bist Brain.\nHARTE GRENZEN: Keine Secrets.\n", encoding="utf-8")
            style_file = tdir / "style.md"

            ns, _ = _extract_chat_daemon_prompt_helpers(
                tmp_cfg_dir=tdir, persona_file=persona_file, style_file=style_file,
            )
            build_prompt = ns["build_prompt"]
            card_doc = {
                "quelle": "card-note",
                "card_id": "mail-train-m1",
                "card_thema": "Search Console 404",
                "card_draft": "Entwurf-Text",
            }
            with mock.patch.dict(os.environ, {"OCTO_CONFIG_DIR": str(tdir)}):
                ro_prompt = build_prompt("Bitte prüfen", card_doc, has_session=False, att_paths=[], readonly=True)
                rw_prompt = build_prompt("Bitte prüfen", card_doc, has_session=False, att_paths=[], readonly=False)

            # Readonly prompt MUST include explicit workspace sandbox warning
            self.assertIn("READ-ONLY-SANDBOX", ro_prompt)
            self.assertIn("auto-denied", ro_prompt)
            self.assertIn("octo-store list <collection>", ro_prompt)

            # Readonly prompt MUST omit vm-chrome SKILL.md and interactive write/board-action hints
            self.assertNotIn("Octo 24/7 VM Chrome Bridge", ro_prompt)
            self.assertNotIn("AGENTIC GOAL-WIZARD", ro_prompt)
            self.assertNotIn("LERNEN AUS KARTEN-CHAT", ro_prompt)
            self.assertNotIn("MEETING-MODUL VORLADEN", ro_prompt)
            self.assertNotIn("hänge sie am Ende exakt zwischen <DRAFT> und </DRAFT>", ro_prompt)

            # Regular interactive prompt keeps all normal hints
            self.assertNotIn("READ-ONLY-SANDBOX", rw_prompt)
            self.assertIn("AGENTIC GOAL-WIZARD", rw_prompt)
            self.assertIn("LERNEN AUS KARTEN-CHAT", rw_prompt)
            self.assertIn("MEETING-MODUL VORLADEN", rw_prompt)
            self.assertIn("<DRAFT>", rw_prompt)

    def test_readonly_auto_denied_detection_and_retry_warning(self):
        with tempfile.TemporaryDirectory() as td:
            tdir = pathlib.Path(td)
            ns, src = _extract_chat_daemon_prompt_helpers(
                tmp_cfg_dir=tdir, persona_file=tdir / "p.md", style_file=tdir / "s.md",
            )
            detect = ns["_is_readonly_auto_denied"]
            append_warn = ns["_append_readonly_retry_warning"]

            err = (
                'jetski: no output produced — a tool required the "read_file" permission '
                "that headless mode cannot prompt for, so it was auto-denied."
            )
            self.assertTrue(detect(err))
            self.assertFalse(detect("Timeout after 300s"))
            self.assertFalse(detect(""))

            retried = append_warn("BASE PROMPT", err)
            self.assertIn("RETRY NACH SANDBOX-ABBRUCH", retried)
            self.assertIn("~/.config/octo/*", retried)
            self.assertIn("octo-store get/list <collection>", retried)

            # Verify handler passes readonly=is_card_note to build_prompt and wires retry
            self.assertIn("readonly=is_card_note", src)
            self.assertIn("if not raw_ans and is_card_note and _is_readonly_auto_denied", src)
            self.assertIn("session_id = None if is_card_note else load_session_id(db, thread_id)", src)


class TestIssue30OctoStoreCLI(unittest.TestCase):
    def _run_store(self, *args: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as td:
            cfg = pathlib.Path(td) / "config.json"
            cfg.write_text(json.dumps({"project": "demo-proj", "bucket": "demo-bucket"}), encoding="utf-8")
            env = dict(os.environ, OCTO_CONFIG=str(cfg))
            return subprocess.run(
                [sys.executable, str(REPO / "core" / "octo-store"), *args],
                env=env, capture_output=True, text=True, timeout=10, check=False,
            )

    def test_list_without_collection_exits_2_without_index_error(self):
        r = self._run_store("list")
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("IndexError", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("octo-store list requires <collection>", r.stderr)

    def test_other_commands_missing_args_exit_2_without_traceback(self):
        for cmd in (["get"], ["delete"], ["set", "chat/1"], ["update", "chat/1"], ["notify"], ["push-bild", "a"], ["pull-aufnahme", "a"]):
            r = self._run_store(*cmd)
            self.assertEqual(r.returncode, 2, f"cmd={cmd} stderr={r.stderr}")
            self.assertNotIn("Traceback", r.stderr)
            self.assertNotIn("IndexError", r.stderr)

    def test_help_mentions_octo_store_and_not_legacy_tafel(self):
        r = self._run_store("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("octo-store list <collection>", r.stdout)
        self.assertNotIn("tafel list", r.stdout)


class TestIssue30OctoMailSearchAlias(unittest.TestCase):
    def test_search_subcommand_accepts_positional_and_flag_query(self):
        om = _load("om_30_test", "core/octo-mail")
        captured: list[tuple[str, int]] = []

        def _fake_cmd_list(args):
            captured.append((args.query, args.limit))
            return 0

        with mock.patch.object(om, "cmd_list", side_effect=_fake_cmd_list):
            with mock.patch.object(sys, "argv", ["octo-mail", "search", "from:alice@example.com"]):
                self.assertEqual(om.main(), 0)
            with mock.patch.object(sys, "argv", ["octo-mail", "search", "-q", "subject:invoice", "-n", "5"]):
                self.assertEqual(om.main(), 0)
            with mock.patch.object(sys, "argv", ["octo-mail", "search"]):
                self.assertEqual(om.main(), 0)

        self.assertEqual(
            captured,
            [
                ("from:alice@example.com", 10),
                ("subject:invoice", 5),
                ("in:inbox", 10),
            ],
        )


if __name__ == "__main__":
    unittest.main()
