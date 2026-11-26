"""Regression tests for Issue #14: preserve msg_id/thread_id/job_key across run_check/execute_plan/snooze."""
import importlib.machinery
import importlib.util
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]


def _load_worker():
    p = str(REPO / "core/octo-queue-worker")
    spec = importlib.util.spec_from_loader(
        "octo_queue_worker_mod",
        importlib.machinery.SourceFileLoader("octo_queue_worker_mod", p),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestQueueMailContextPropagation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.worker = _load_worker()

    def test_mail_train_run_check_e2e_archive_and_snooze_call_archive_mail_thread(self):
        w = self.worker
        stored_docs: dict[str, dict] = {}
        posted_cards: dict[str, dict] = {}
        archived_calls: list[tuple[str, str, str]] = []

        def fake_tafel(cmd: str, path: str, data: str = ""):
            if cmd == "set":
                stored_docs[path] = json.loads(data)
            return 0, "", ""

        def fake_post_card(card_id: str, doc: dict, **kwargs):
            posted_cards[card_id] = doc
            return 0, "ok"

        def fake_archive(msg_id: str, label: str = "Agent/Admin", thread_id: str = "") -> str:
            archived_calls.append((msg_id, label, thread_id))
            return f"mail_archived:{msg_id}({label})"

        orig_card = {
            "id": "mail-train-msg123",
            "arm": "Inbox",
            "thema": "Rechnung prüfen",
            "thread_id": "thr999",
            "job_key": "inbox",
            "karte": {
                "text": "Bitte Rechnung prüfen.",
                "button_actions": {
                    "check": {"type": "run_check", "arm": "Ops", "task": "Detail-Check Rechnung"},
                },
            },
        }

        fake_proc = subprocess.CompletedProcess(
            args=["agy"],
            returncode=0,
            stdout='Befund ok.\n<ACTION>{"label":"📁 Erledigt / archivieren","type":"archive","mail_label":"Agent/Finance"}</ACTION>',
            stderr="",
        )

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(w, "tafel", side_effect=fake_tafel), \
             mock.patch.object(w, "post_board_card", side_effect=fake_post_card), \
             mock.patch.object(w, "archive_mail_thread", side_effect=fake_archive), \
             mock.patch.object(w, "is_emergency_stopped", return_value=False), \
             mock.patch.object(w, "log_feedback"), \
             mock.patch.object(w.subprocess, "run", return_value=fake_proc):
            res_check = w.execute_button_action(orig_card, "check")
            self.assertIn("run_check->queue->q-", res_check)

            q_docs = [doc for k, doc in stored_docs.items() if k.startswith("queue/q-")]
            self.assertEqual(len(q_docs), 1)
            payload = q_docs[0]["payload"]
            self.assertEqual(payload["msg_id"], "msg123")
            self.assertEqual(payload["thread_id"], "thr999")
            self.assertEqual(payload["job_key"], "inbox")

            qid = q_docs[0]["id"]
            res_e2e = w.run_e2e_role_step(
                td, "Ops", qid, "Detail-Check Rechnung", "Brief",
                msg_id=payload["msg_id"],
                thread_id=payload["thread_id"],
                job_key=payload["job_key"],
            )
            self.assertEqual(res_e2e, f"e2e_card->e2e-{qid}")
            e2e_card = posted_cards[f"e2e-{qid}"]
            e2e_card["id"] = f"e2e-{qid}"
            self.assertEqual(e2e_card["msg_id"], "msg123")
            self.assertEqual(e2e_card["thread_id"], "thr999")
            self.assertEqual(e2e_card["job_key"], "inbox")
            self.assertEqual(e2e_card["karte"]["button_actions"]["ja"]["label"], "Agent/Finance")

            # Clicking archive on e2e-q-* must archive the Gmail thread with inherited msg_id/thread_id
            res_arch = w.execute_button_action(e2e_card, "ja")
            self.assertIn("mail_archived:msg123(Agent/Finance)", res_arch)
            self.assertEqual(archived_calls, [("msg123", "Agent/Finance", "thr999")])

            # Clicking snooze on e2e-q-* must also archive Gmail + preserve msg_id/thread_id in snooze payload
            archived_calls.clear()
            e2e_snooze = dict(e2e_card)
            e2e_snooze["karte"] = {
                "text": "Später prüfen",
                "button_actions": {
                    "ja": {"type": "snooze", "due": "2026-12-01", "arm": "Ops", "task": "Nachfassen"},
                },
            }
            res_snz = w.execute_button_action(e2e_snooze, "ja")
            self.assertIn("snoozed->2026-12-01", res_snz)
            self.assertEqual(archived_calls, [("msg123", "Agent/Admin", "thr999")])
            snz_docs = [doc for k, doc in stored_docs.items() if k.startswith("queue/snooze-")]
            self.assertEqual(len(snz_docs), 1)
            self.assertEqual(snz_docs[0]["payload"]["msg_id"], "msg123")
            self.assertEqual(snz_docs[0]["payload"]["thread_id"], "thr999")
            self.assertEqual(snz_docs[0]["payload"]["job_key"], "inbox")

    def test_multistep_chain_preserves_mail_context(self):
        w = self.worker
        stored_docs: dict[str, dict] = {}
        posted_cards: dict[str, dict] = {}
        archived_calls: list[tuple[str, str, str]] = []

        def fake_tafel(cmd: str, path: str, data: str = ""):
            if cmd == "set":
                stored_docs[path] = json.loads(data)
            return 0, "", ""

        def fake_post_card(card_id: str, doc: dict, **kwargs):
            posted_cards[card_id] = doc
            return 0, "ok"

        def fake_archive(msg_id: str, label: str = "Agent/Admin", thread_id: str = "") -> str:
            archived_calls.append((msg_id, label, thread_id))
            return f"mail_archived:{msg_id}({label})"

        step1_card = {
            "id": "e2e-q-1",
            "arm": "Ops",
            "thema": "Schritt 1",
            "msg_id": "msg_chain",
            "thread_id": "thr_chain",
            "job_key": "inbox",
            "karte": {
                "text": "Plan ausführen",
                "button_actions": {
                    "ja": {"type": "execute_plan", "arm": "Ops", "task": "Schritt 2"},
                },
            },
        }
        fake_proc = subprocess.CompletedProcess(
            args=["agy"],
            returncode=0,
            stdout='Fertig.\n<ACTION>{"label":"📁 Erledigt","type":"archive","mail_label":"INVALID/../LABEL"}</ACTION>',
            stderr="",
        )

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(w, "tafel", side_effect=fake_tafel), \
             mock.patch.object(w, "post_board_card", side_effect=fake_post_card), \
             mock.patch.object(w, "archive_mail_thread", side_effect=fake_archive), \
             mock.patch.object(w, "is_emergency_stopped", return_value=False), \
             mock.patch.object(w, "log_feedback"), \
             mock.patch.object(w.subprocess, "run", return_value=fake_proc):
            w.execute_button_action(step1_card, "ja")
            q_doc = next(doc for k, doc in stored_docs.items() if k.startswith("queue/q-"))
            p = q_doc["payload"]
            self.assertEqual((p["msg_id"], p["thread_id"], p["job_key"]), ("msg_chain", "thr_chain", "inbox"))

            w.run_e2e_role_step(
                td, "Ops", "q-2", "Schritt 2", "Brief 2",
                msg_id=p["msg_id"], thread_id=p["thread_id"], job_key=p["job_key"],
            )
            step2_card = posted_cards["e2e-q-2"]
            step2_card["id"] = "e2e-q-2"
            # Invalid mail_label must be rejected by strict Agent/* allowlist
            self.assertNotIn("label", step2_card["karte"]["button_actions"]["ja"])

            w.execute_button_action(step2_card, "ja")
            self.assertEqual(archived_calls, [("msg_chain", "Agent/FYI", "thr_chain")])

    def test_archive_and_snooze_without_msg_id_log_honest_card_only_status(self):
        w = self.worker
        archived_calls: list = []

        def fake_tafel(cmd: str, path: str, data: str = ""):
            return 0, "", ""

        with mock.patch.object(w, "tafel", side_effect=fake_tafel), \
             mock.patch.object(w, "archive_mail_thread", side_effect=lambda *a, **kw: archived_calls.append(a)), \
             mock.patch.object(w, "log_feedback"):
            card_arch = {
                "id": "e2e-q-nomail",
                "arm": "Ops",
                "thema": "Interne Aufgabe",
                "karte": {"button_actions": {"ja": {"type": "archive"}}},
            }
            res_arch = w.execute_button_action(card_arch, "ja")
            self.assertEqual(res_arch, "card_only_archived")

            card_snz = {
                "id": "e2e-q-nomail-2",
                "arm": "Ops",
                "thema": "Interne Aufgabe",
                "karte": {"button_actions": {"ja": {"type": "snooze", "due": "2026-12-05"}}},
            }
            res_snz = w.execute_button_action(card_snz, "ja")
            self.assertIn("card_only_snoozed", res_snz)
            self.assertEqual(archived_calls, [])


if __name__ == "__main__":
    unittest.main()
