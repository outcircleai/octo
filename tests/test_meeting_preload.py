"""Unit tests for Issue #15: Meeting preload API, persistent briefing anchor, fast coach mode, and chat handoff."""
import importlib.machinery
import importlib.util
import json
import pathlib
import sys
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]


def _load(rel: str, name: str):
    p = str(REPO / rel)
    spec = importlib.util.spec_from_loader(name, importlib.machinery.SourceFileLoader(name, p))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestMeetingPreloadAndCoach(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(REPO / "modules/meeting"))
        cls.arch_mod = _load("modules/meeting/architect.py", "octo_meeting_architect")
        try:
            cls.board_mod = _load("board/mod_meeting.py", "octo_board_mod_meeting")
        except ModuleNotFoundError:
            cls.board_mod = None

    def test_preload_doc_backward_compatible_and_structured(self):
        self.assertIsNotNone(self.board_mod)
        empty_doc = self.board_mod.build_preloaded_meeting_doc("m-aabbccddeef1", {})
        self.assertEqual(empty_doc["version"], 0)
        self.assertTrue(empty_doc["sketch_enabled"])
        self.assertEqual(empty_doc["briefing"], "")
        self.assertEqual(empty_doc["missing_topics"], [])

        pre_doc = self.board_mod.build_preloaded_meeting_doc("m-aabbccddeef2", {
            "title": "Pilot-Gespräch Acme",
            "briefing": {
                "goal": "2-Wochen-Pilot vereinbaren",
                "counterpart": "VP Marketing",
                "guardrails": ["Kein kostenloser Voll-Rollout", "Max 3 Sprachen im Test"],
            },
            "missing_topics": [
                "Welche 2 Märkte haben höchste Priorität?",
                {"category": "Budget", "question": "Wer gibt das Pilot-Budget frei?", "priority": "high"},
            ],
        })
        self.assertEqual(pre_doc["version"], 1)
        self.assertFalse(pre_doc["sketch_enabled"])
        self.assertIn("2-Wochen-Pilot vereinbaren", pre_doc["briefing"])
        self.assertIn("Kein kostenloser Voll-Rollout", pre_doc["briefing"])
        self.assertEqual(len(pre_doc["missing_topics"]), 2)
        self.assertEqual(pre_doc["missing_topics"][0]["source"], "briefing")
        self.assertEqual(pre_doc["next_move"], "Welche 2 Märkte haben höchste Priorität?")

    def test_briefing_persists_after_more_than_15_transcript_updates_and_fast_coach_mode(self):
        arch = self.arch_mod.MeetingArchitect()
        custom_mermaid = 'flowchart LR\n  A["Start-Visual"] --> B["Pilot"]'
        st = arch.preload({
            "title": "Sales-Call Beta",
            "briefing": "ZIEL: Jahresvertrag pitchen. LEITPLANKE: Preis nicht unter 1.500 EUR/Monat.",
            "missing_topics": ["Wie hoch ist euer monatliches Ad-Volumen?", "Wer unterschreibt?"],
            "mermaid": custom_mermaid,
            "sketch_enabled": False,
        })
        self.assertEqual(st["version"], 1)
        self.assertFalse(st["sketch_enabled"])
        self.assertIn("1.500 EUR/Monat", st["briefing"])

        # Roundtrip through to_dict / from_dict preserves briefing, next_move, hook
        reloaded = self.arch_mod.MeetingState.from_dict(st)
        self.assertEqual(reloaded.briefing, st["briefing"])
        self.assertEqual(reloaded.next_move, "Wie hoch ist euer monatliches Ad-Volumen?")

        seen_prompts: list[tuple[str, bool]] = []

        def fake_call_llm(prompt: str, fast: bool = False) -> str:
            seen_prompts.append((prompt, fast))
            return json.dumps({
                "title": "Sales-Call Beta",
                "summary": "Volumen geklärt, jetzt Entscheidungsträger prüfen.",
                "next_move": "Wer muss den Pilot final freigeben?",
                "hook": "Gegenüber nannte 40 Ads/Monat — perfekter Hebel für ROI-Rechnung.",
                "missing_topics": [
                    {"id": "b-1", "category": "Briefing", "question": "Wie hoch ist euer monatliches Ad-Volumen?", "priority": "high", "status": "resolved", "answer": "40 Ads/Monat", "source": "briefing"},
                    {"id": "b-2", "category": "Briefing", "question": "Wer unterschreibt?", "priority": "high", "status": "open", "answer": "", "source": "briefing"},
                ],
                "decisions": ["Aktuelles Volumen: 40 Video-Ads/Monat"],
            }, ensure_ascii=False)

        with mock.patch.object(arch, "_call_llm", side_effect=fake_call_llm):
            for i in range(18):
                arch.update_from_transcript(f"Gesprächsabschnitt Nummer {i + 1}: Details zum Workflow.")

        self.assertEqual(len(seen_prompts), 18)
        # Every single call in coach mode must use fast=True and keep the permanent briefing anchor
        last_prompt, last_fast = seen_prompts[-1]
        self.assertTrue(last_fast)
        self.assertIn("BRIEFING (DAUERHAFTER ANKER", last_prompt)
        self.assertIn("1.500 EUR/Monat", last_prompt)
        self.assertIn("Visualisierung ist aktuell AUS", last_prompt)
        # Preloaded start mermaid must remain untouched in coach mode
        self.assertEqual(arch.state.mermaid, custom_mermaid)
        self.assertEqual(arch.state.next_move, "Wer muss den Pilot final freigeben?")
        self.assertIn("40 Ads/Monat", arch.state.hook)
        self.assertEqual(arch.state.missing_topics[0]["status"], "resolved")

        # Full mode prompt also retains briefing after >15 turns
        arch.set_sketch_enabled(True)
        full_prompt = arch._build_prompt("Noch ein neuer Punkt")
        self.assertIn("1.500 EUR/Monat", full_prompt)

    def test_chat_daemon_meeting_handoff_respects_enabled_modules(self):
        try:
            chat_mod = _load("core/octo-chat-daemon", "octo_chat_daemon_meeting_test")
        except ModuleNotFoundError:
            self.skipTest("google.cloud.firestore not installed in this python environment")

        written_docs: dict[str, dict] = {}
        control_events: list[dict] = []

        class FakeDoc:
            def __init__(self, key: str):
                self.key = key

            def set(self, data: dict):
                written_docs[self.key] = data

        class FakeCol:
            def __init__(self, name: str):
                self.name = name

            def document(self, doc_id: str):
                return FakeDoc(f"{self.name}/{doc_id}")

            def add(self, data: dict):
                control_events.append(data)

        class FakeDB:
            def collection(self, name: str):
                return FakeCol(name)

        db = FakeDB()
        with mock.patch.object(chat_mod, "ENABLED_MODULES", []):
            tok_disabled = chat_mod.create_preloaded_meeting_session(db, {"title": "Test", "briefing": "B"})
            self.assertEqual(tok_disabled, "")
            self.assertEqual(written_docs, {})

        with mock.patch.object(chat_mod, "ENABLED_MODULES", ["meeting"]):
            tok = chat_mod.create_preloaded_meeting_session(db, {
                "title": "Partner-Call",
                "briefing": "Ziel: Kooperation klären",
                "missing_topics": ["Welche Konditionen?"],
                "sketch_enabled": False,
            })
            self.assertTrue(tok.startswith("m-"))
            self.assertIn(f"meeting_live/{tok}", written_docs)
            doc = written_docs[f"meeting_live/{tok}"]
            self.assertEqual(doc["title"], "Partner-Call")
            self.assertEqual(doc["briefing"], "Ziel: Kooperation klären")
            self.assertFalse(doc["sketch_enabled"])
            self.assertEqual(len(control_events), 1)
            self.assertEqual(control_events[0]["action"], "load")
            self.assertEqual(control_events[0]["token"], tok)

    def test_octo_setup_enable_and_disable_app_dry_run(self):
        import argparse
        import tempfile
        setup_mod = _load("core/octo-setup", "octo_setup_app_toggle_test")
        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            cfg_dir = td_path / ".config/octo"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            cfg_file = cfg_dir / "privat.json"
            cfg_file.write_text(json.dumps({
                "project": "demo-proj",
                "url": "https://octo.example.com",
                "core": {"owner_name": "Alex", "org_name": "DemoOrg"},
            }), encoding="utf-8")
            with mock.patch.object(setup_mod, "HOME", td_path), \
                 mock.patch.object(setup_mod, "CFG_DIR", cfg_dir), \
                 mock.patch.object(setup_mod, "_resolve_instance_name", return_value=("privat", cfg_file)):
                rc_en = setup_mod.cmd_enable_app(argparse.Namespace(app="meeting", instance="privat", no_deploy=True, dry_run=True))
                self.assertEqual(rc_en, 0)
                cfg_after = json.loads(cfg_file.read_text(encoding="utf-8"))
                self.assertIn("meeting", cfg_after["enabled_modules"])
                env_file = cfg_dir / "meeting-bot.env"
                self.assertTrue(env_file.is_file())
                env_txt = env_file.read_text(encoding="utf-8")
                self.assertIn("OCTO_PROJECT=demo-proj", env_txt)
                self.assertIn("OCTO_BOARD_URL=https://octo.example.com", env_txt)
                unit_file = td_path / ".config/systemd/user/meeting-bot.service"
                self.assertTrue(unit_file.is_file())
                self.assertIn("modules/meeting", unit_file.read_text(encoding="utf-8"))

                rc_dis = setup_mod.cmd_disable_app(argparse.Namespace(app="meeting", instance="privat", no_deploy=True, dry_run=True))
                self.assertEqual(rc_dis, 0)
                cfg_dis = json.loads(cfg_file.read_text(encoding="utf-8"))
                self.assertNotIn("meeting", cfg_dis["enabled_modules"])


if __name__ == "__main__":
    unittest.main()
