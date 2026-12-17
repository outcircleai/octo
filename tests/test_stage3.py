#!/usr/bin/env python3
"""Stage 3 verification suite: zero-cloud octo_setup init, password, systemd, doctor & stop/resume."""
from __future__ import annotations

import json
import pathlib
import stat
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import octo_setup
import octo_store
from test_stage2 import MemoryBoardStore


class TestStage3SetupCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryBoardStore()

    def test_octo_setup_init_systemd_doctor_and_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_p = pathlib.Path(td) / "config.json"
            db_p = pathlib.Path(td) / "octo.db"
            rc1, out1 = octo_setup.cmd_init(cfg_p, REPO_ROOT / "config" / "octo.example.json", db_path=str(db_p))
            self.assertEqual(rc1, 0)
            self.assertTrue(out1["created"])
            self.assertTrue(out1.get("initial_password"))
            self.assertEqual(stat.S_IMODE(cfg_p.stat().st_mode), 0o600)
            self.assertTrue(db_p.is_file())
            self.assertEqual(stat.S_IMODE(db_p.stat().st_mode), 0o600)
            # Generated config MUST load cleanly in OctoStore with zero cloud/GCP/legacy-google settings
            st_check = octo_store.OctoStore(config_path=str(cfg_p))
            self.assertEqual(st_check.db_path, str(db_p))
            self.assertEqual(st_check.url, "http://127.0.0.1:8787")
            self.assertNotIn("google", st_check.cfg)
            self.assertNotIn("mail_triage", st_check.cfg)
            rc2, out2 = octo_setup.cmd_init(cfg_p, REPO_ROOT / "config" / "octo.example.json", db_path=str(db_p))
            self.assertEqual(rc2, 0)
            self.assertFalse(out2["created"])

            # Password rotation via set-password works and persists 0600
            rc_pw, _ = octo_setup.cmd_set_password(cfg_p, "new-owner-pass-2026")
            self.assertEqual(rc_pw, 0)
            cfg_after = json.loads(cfg_p.read_text(encoding="utf-8"))
            self.assertTrue(octo_store.verify_password("new-owner-pass-2026", cfg_after["auth"]["password_hash"]))

            # Systemd units: Type=simple, Restart=always, zero standalone timers
            units = octo_setup.render_systemd_units(REPO_ROOT)
            self.assertEqual(sorted(units.keys()), ["octo-board.service", "octo-chat.service", "octo-worker.service"])
            for content in units.values():
                self.assertIn("Type=simple", content)
                self.assertIn("Restart=always", content)
                self.assertNotIn("[Timer]", content)

            # Doctor passes green on a fresh greenfield config without any Google/GCP setup
            cfg_after["chat"] = {"mode": "agent", "cmd": []}
            cfg_p.write_text(json.dumps(cfg_after), encoding="utf-8")
            rc_doc, doc_out = octo_setup.cmd_doctor(cfg_path=cfg_p, repo_root=REPO_ROOT)
            self.assertEqual(rc_doc, 0, doc_out)
            self.assertTrue(doc_out["ok"])
            check_names = {c["name"] for c in doc_out["checks"]}
            self.assertIn("mcp_optional", check_names)
            self.assertNotIn("google_optional", check_names)

        # Stop / resume CLI helper
        rc_s, _ = octo_setup.cmd_stop_toggle(self.store, "mcp", True)
        self.assertEqual(rc_s, 0)
        self.assertIs(self.store.get_doc("stopps", "mcp")["active"], True)
        rc_srv, _ = octo_setup.cmd_stop_toggle(self.store, "mcp:gmail", True)
        self.assertEqual(rc_srv, 0)
        self.assertIs(self.store.get_doc("stopps", "mcp-gmail")["active"], True)
        rc_bad, _ = octo_setup.cmd_stop_toggle(self.store, "bogus", True)
        self.assertEqual(rc_bad, 1)


if __name__ == "__main__":
    unittest.main()
