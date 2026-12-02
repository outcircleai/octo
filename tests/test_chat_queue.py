"""Unit tests for Issue #17 fixes in core/octo-chat-daemon (TurnQueue concurrency, cancel & kill_proc_group)."""
import importlib.machinery
import importlib.util
import pathlib
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
DAEMON_PATH = REPO / "core" / "octo-chat-daemon"


def _load_daemon_module():
    loader = importlib.machinery.SourceFileLoader("octo_chat_daemon_mod", str(DAEMON_PATH))
    spec = importlib.util.spec_from_loader("octo_chat_daemon_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    fake_google = mock.MagicMock()
    with mock.patch.dict(sys.modules, {
        "google": fake_google,
        "google.cloud": fake_google,
        "google.cloud.firestore": fake_google,
        "google.cloud.storage": fake_google,
    }):
        loader.exec_module(mod)
    return mod


class TestChatDaemonTurnQueue(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_daemon_module()

    def test_parallel_slots_allow_multiple_concurrent_chats(self):
        q = self.mod.TurnQueue(max_concurrent=3)
        self.assertTrue(q.enter("c1"))
        self.assertTrue(q.enter("c2"))
        self.assertTrue(q.enter("c3"))

        waited = []
        entered_c4 = threading.Event()

        def _worker():
            if q.enter("c4", on_wait=lambda pos: waited.append(pos)):
                entered_c4.set()

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        time.sleep(0.15)
        self.assertEqual(waited, [1])
        self.assertFalse(entered_c4.is_set())

        q.leave("c2")
        self.assertTrue(entered_c4.wait(timeout=2.0))
        q.leave("c1")
        q.leave("c3")
        q.leave("c4")

    def test_cancel_unblocks_queued_turn_immediately(self):
        q = self.mod.TurnQueue(max_concurrent=1)
        self.assertTrue(q.enter("c1"))
        res = []

        def _worker():
            res.append(q.enter("c2"))

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        time.sleep(0.1)
        q.cancel("c2")
        t.join(timeout=2.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(res, [False])
        q.leave("c1")

    def test_kill_proc_group_terminates_child_holding_stdout(self):
        import os
        proc = subprocess.Popen(
            ["bash", "-c", "sleep 30 & echo $!; wait"],
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        child_pid = int(proc.stdout.readline().strip())
        self.mod.kill_proc_group(proc, grace_s=1.0)
        self.assertIsNotNone(proc.poll())
        # Verify the grandchild process in the group was actually terminated (not orphaned)
        time.sleep(0.1)
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)


if __name__ == "__main__":
    unittest.main()
