#!/usr/bin/env python3
"""Unit tests for Phase 1 Reliability & Cost fixes:
- EffectLedger safe stale-claim reclaim (claimed + reversible/self_heal + dead PID + age)
- octo-queue-worker _STOPPS_CACHE 5s TTL + fail-closed refresh
- octo-browser-daemon on_snapshot watchers + deduplication
"""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "core"))
import octo_kernel


def _load_script(name: str, rel_path: str, extra_modules: dict | None = None):
    loader = importlib.machinery.SourceFileLoader(name, str(REPO / rel_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    if extra_modules:
        with mock.patch.dict(sys.modules, extra_modules):
            loader.exec_module(mod)
    else:
        loader.exec_module(mod)
    return mod


class TestEffectLedgerSafeReclaim(unittest.TestCase):
    def _write_claim(self, ledger: octo_kernel.EffectLedger, key: str, payload: dict) -> None:
        ledger.effects_dir.mkdir(parents=True, exist_ok=True)
        ledger._target(key).write_text(json.dumps(payload) + "\n", encoding="utf-8")

    def test_reclaims_stale_reversible_with_dead_pid(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = octo_kernel.EffectLedger(pathlib.Path(td), reclaim_after_s=60.0)
            self._write_claim(ledger, "k-rev", {
                "key": "k-rev",
                "status": "claimed",
                "claimed_epoch": time.time() - 120.0,
                "pid": 999999,
                "meta": {"action_class": "reversible"},
            })
            with mock.patch.object(octo_kernel, "_is_pid_alive", return_value=False):
                self.assertTrue(ledger.claim_effect("k-rev", {"action_class": "reversible"}))
            events = [json.loads(ln) for ln in ledger.events_file.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(e["type"] == "effect_reclaimed" and e["key"] == "k-rev" for e in events))

    def test_reclaims_stale_self_heal_with_dead_pid(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = octo_kernel.EffectLedger(pathlib.Path(td), reclaim_after_s=60.0)
            self._write_claim(ledger, "k-heal", {
                "key": "k-heal",
                "status": "claimed",
                "claimed_epoch": time.time() - 120.0,
                "pid": 999998,
                "meta": {"action_class": "self_heal"},
            })
            with mock.patch.object(octo_kernel, "_is_pid_alive", return_value=False):
                self.assertTrue(ledger.claim_effect("k-heal", {"action_class": "self_heal"}))

    def test_never_reclaims_done_or_external_or_destructive(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = octo_kernel.EffectLedger(pathlib.Path(td), reclaim_after_s=1.0)
            cases = [
                ("k-done", {"key": "k-done", "status": "done", "claimed_epoch": 0, "pid": 999999, "meta": {"action_class": "reversible"}}),
                ("k-ext", {"key": "k-ext", "status": "claimed", "claimed_epoch": 0, "pid": 999999, "meta": {"action_class": "external"}}),
                ("k-dest", {"key": "k-dest", "status": "claimed", "claimed_epoch": 0, "pid": 999999, "meta": {"action_class": "destructive"}}),
                ("k-unk", {"key": "k-unk", "status": "claimed", "claimed_epoch": 0, "pid": 999999, "meta": {}}),
            ]
            with mock.patch.object(octo_kernel, "_is_pid_alive", return_value=False):
                for key, payload in cases:
                    self._write_claim(ledger, key, payload)
                    self.assertFalse(ledger.claim_effect(key, payload["meta"]), f"Must NEVER reclaim {key}")

    def test_never_reclaims_live_pid_or_fresh_claim_or_corrupt_json(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = octo_kernel.EffectLedger(pathlib.Path(td), reclaim_after_s=600.0)
            # Live PID (current process) -> must NOT reclaim even if old
            self._write_claim(ledger, "k-live", {
                "key": "k-live",
                "status": "claimed",
                "claimed_epoch": 0,
                "pid": os.getpid(),
                "meta": {"action_class": "reversible"},
            })
            self.assertFalse(ledger.claim_effect("k-live", {"action_class": "reversible"}))

            # Fresh claim (< 600s) -> must NOT reclaim even if dead PID
            self._write_claim(ledger, "k-fresh", {
                "key": "k-fresh",
                "status": "claimed",
                "claimed_epoch": time.time() - 10.0,
                "pid": 999997,
                "meta": {"action_class": "reversible"},
            })
            with mock.patch.object(octo_kernel, "_is_pid_alive", return_value=False):
                self.assertFalse(ledger.claim_effect("k-fresh", {"action_class": "reversible"}))

            # Corrupt JSON -> fail-closed (must NOT reclaim)
            ledger.effects_dir.mkdir(parents=True, exist_ok=True)
            ledger._target("k-corrupt").write_text("{broken json", encoding="utf-8")
            self.assertFalse(ledger.claim_effect("k-corrupt", {"action_class": "reversible"}))


class TestStoppsCacheTTL(unittest.TestCase):
    def test_stopps_cache_expires_after_ttl_and_fails_closed(self):
        qw = _load_script("octo_qw_stopps_test", "core/octo-queue-worker")
        qw.reset_stopps_cache()
        qw._STOPPS_CACHE_TTL_S = 5.0

        now_val = [100.0]
        calls = [0]

        def fake_tafel(*args):
            calls[0] += 1
            if calls[0] == 1:
                return 0, "", ""
            if calls[0] == 2:
                return 0, json.dumps({"name": "sales", "aktiv": True}) + "\n", ""
            return 1, "", "firestore unreachable"

        with mock.patch.object(qw.time, "monotonic", side_effect=lambda: now_val[0]), \
             mock.patch.object(qw, "tafel", side_effect=fake_tafel), \
             mock.patch.object(qw, "log_feedback"):
            # t=100: initial fetch -> empty
            self.assertEqual(qw.active_stopps(), set())
            self.assertEqual(calls[0], 1)
            # t=103 (< 5s): cached -> no extra Firestore read
            now_val[0] = 103.0
            self.assertEqual(qw.active_stopps(), set())
            self.assertEqual(calls[0], 1)
            # t=106 (>= 5s): TTL expired -> fetches newly activated NOT-AUS!
            now_val[0] = 106.0
            self.assertEqual(qw.active_stopps(), {"sales"})
            self.assertEqual(calls[0], 2)
            # t=112 (>= 5s): Firestore fails -> FAIL-CLOSED {"all"} + cache cleared
            now_val[0] = 112.0
            self.assertEqual(qw.active_stopps(), {"all"})
            self.assertIsNone(qw._STOPPS_CACHE)


class TestBrowserDaemonSnapshot(unittest.TestCase):
    def test_attach_watchers_enqueues_once_and_sets_connector_event(self):
        fake_google = mock.MagicMock()
        fake_pw = mock.MagicMock()
        bd = _load_script(
            "octo_bd_test",
            "core/octo-browser-daemon",
            extra_modules={
                "google": fake_google,
                "google.cloud": fake_google,
                "google.cloud.firestore": fake_google,
                "google.cloud.firestore_v1": fake_google,
                "google.cloud.firestore_v1.base_query": fake_google,
                "playwright": fake_pw,
                "playwright.async_api": fake_pw,
            },
        )

        callbacks = {}

        class FakeQuery:
            def __init__(self, col_name):
                self.col_name = col_name

            def where(self, filter=None):
                return self

            def on_snapshot(self, cb):
                callbacks[self.col_name] = cb
                w = mock.MagicMock()
                return w

        class FakeDB:
            def collection(self, name):
                return FakeQuery(name)

        class FakeSnap:
            def __init__(self, sid, data):
                self.id = sid
                self._data = data

            def to_dict(self):
                return dict(self._data)

        async def _run():
            loop = asyncio.get_running_loop()
            q: asyncio.Queue = asyncio.Queue()
            ev = asyncio.Event()
            wake = asyncio.Event()
            seen: set[str] = set()
            bd._attach_watchers(FakeDB(), loop, q, ev, wake, seen)
            self.assertIn("browser_sessions", callbacks)
            self.assertIn("connector_requests", callbacks)

            # Fire duplicate starting session snapshots -> must enqueue only once and set wake!
            s1 = FakeSnap("br-111", {"status": "starting", "portal_id": "demo"})
            callbacks["browser_sessions"]([s1], [], None)
            callbacks["browser_sessions"]([s1], [], None)
            callbacks["connector_requests"]([FakeSnap("req-1", {"processed": False})], [], None)
            await asyncio.sleep(0.02)

            self.assertEqual(q.qsize(), 1)
            sid, doc = q.get_nowait()
            self.assertEqual(sid, "br-111")
            self.assertEqual(doc["portal_id"], "demo")
            self.assertTrue(ev.is_set())
            self.assertTrue(wake.is_set())

        asyncio.run(_run())

    def test_attach_watchers_cleans_up_sess_watch_if_conn_watch_raises(self):
        fake_google = mock.MagicMock()
        fake_pw = mock.MagicMock()
        bd = _load_script(
            "octo_bd_leak_test",
            "core/octo-browser-daemon",
            extra_modules={
                "google": fake_google,
                "google.cloud": fake_google,
                "google.cloud.firestore": fake_google,
                "google.cloud.firestore_v1": fake_google,
                "google.cloud.firestore_v1.base_query": fake_google,
                "playwright": fake_pw,
                "playwright.async_api": fake_pw,
            },
        )
        sess_watch = mock.MagicMock()

        class FailingDB:
            def collection(self, name):
                q = mock.MagicMock()
                q.where.return_value = q
                if name == "browser_sessions":
                    q.on_snapshot.return_value = sess_watch
                else:
                    q.on_snapshot.side_effect = RuntimeError("grpc error")
                return q

        async def _run():
            loop = asyncio.get_running_loop()
            with self.assertRaises(RuntimeError):
                bd._attach_watchers(FailingDB(), loop, asyncio.Queue(), asyncio.Event(), asyncio.Event(), set())
            sess_watch.unsubscribe.assert_called_once()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
