#!/usr/bin/env python3
"""Regression tests for Issue #32:
1. core/octo-schedule-view: next_ts in UTC microseconds (matching systemd timers),
   daemons next_ts=0, and min(queued_run_at, last_iso + interval_s) so far-future
   queued one-shot jobs do not mask the next periodic SLO run.
2. board/static/board.html:
   - Tab 1 footer nextJob considers goals alongside workers (earliest next wins)
   - Tab 1 goalsBarHtml shows compact ↻ HH:MM hint for non-scheduled phases
   - Tab 2 liveAreas/renderRegister includes goal.next, uses 'nächster Lauf:',
     and renders GRÜN/OK instead of misleading '0 WORKER'
   - Tab 4 RADAR distinguishes goal/daemon/agy/script badges, renders 'wartet'
     as yellow ('gelb'), and offers a Goals filter chip.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import pathlib
import re
import shutil
import subprocess
import unittest
from datetime import datetime, timezone
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
BOARD_CORE_JS = REPO / "board" / "static" / "board-core.js"


def _load_schedule_view():
    loader = importlib.machinery.SourceFileLoader(
        "octo_sv_issue32", str(REPO / "core" / "octo-schedule-view")
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _extract_js_function(source: str, name: str) -> str:
    m = re.search(rf"^function {re.escape(name)}\s*\([^)]*\)\s*\{{", source, re.MULTILINE)
    if not m:
        raise AssertionError(f"Function {name} not found in board.html")
    end_m = re.search(r"^\}", source[m.end() :], re.MULTILINE)
    if not end_m:
        raise AssertionError(f"Unclosed top-level function {name}")
    return source[m.start() : m.end() + end_m.end()]


def _find_node() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    nvm_nodes = sorted(pathlib.Path.home().glob(".nvm/versions/node/*/bin/node"), reverse=True)
    return str(nvm_nodes[0]) if nvm_nodes else None


class TestIssue32ScheduleView(unittest.TestCase):
    def test_iso_to_us_and_chronological_sort_with_timers_and_daemons(self):
        sv = _load_schedule_view()
        ts_goal_early = sv._iso_to_us("2026-12-07T09:45:00Z")
        ts_timer_mid = int(datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc).timestamp() * 1_000_000)
        ts_goal_late = sv._iso_to_us("2026-12-07T10:30:00Z")

        self.assertGreater(ts_goal_early, 10**15)
        self.assertEqual(sv._iso_to_us(""), 0)
        self.assertEqual(sv._iso_to_us("not-a-date"), 0)

        entries = [
            {"id": "daemon-a", "next_ts": 0},
            {"id": "goal-late", "next_ts": ts_goal_late},
            {"id": "timer-mid", "next_ts": ts_timer_mid},
            {"id": "goal-early", "next_ts": ts_goal_early},
        ]
        entries.sort(key=lambda e: (e["next_ts"] == 0, e["next_ts"]))
        self.assertEqual(
            [e["id"] for e in entries],
            ["goal-early", "timer-mid", "goal-late", "daemon-a"],
        )

    def test_list_goals_uses_microseconds_and_min_of_queued_and_periodic(self):
        sv = _load_schedule_view()
        sv.CORE_CFG = {
            "periodic_jobs": [
                {"job_key": "alpha-slo", "scope": "g-alpha", "interval_s": 3600},
                {"job_key": "beta-slo", "scope": "g-beta", "interval_s": 3600},
                {"job_key": "backoff-slo", "scope": "g-backoff", "interval_s": 1800},
                {"job_key": "empty-slo", "scope": "g-empty", "interval_s": 1800},
            ]
        }
        fake_goals = [
            {"id": "g-alpha", "scope": "g-alpha", "name": "Alpha", "arm": "AreaA", "enabled": True},
            {"id": "g-beta", "scope": "g-beta", "name": "Beta", "arm": "AreaB", "enabled": True},
            {"id": "g-backoff", "scope": "g-backoff", "name": "Backoff", "arm": "AreaD", "enabled": True},
            {"id": "g-empty", "scope": "g-empty", "name": "Empty", "arm": "AreaC", "enabled": True},
        ]
        fake_queue = [
            # Alpha: last periodic ran at 09:00Z -> next periodic is 10:00Z,
            # while a queued one-shot sits 3 days in the future (12-10T08:00Z).
            # Next run MUST be 10:00Z (periodic), NOT 12-10!
            {"id": "per-alpha-slo", "scope": "g-alpha", "status": "GREEN", "updated_at": "2026-12-07T09:00:00Z"},
            {"id": "oneshot-alpha", "scope": "g-alpha", "status": "queued", "run_at": "2026-12-10T08:00:00Z"},
            # Beta: last periodic ran at 09:00Z -> next periodic is 10:00Z,
            # while a queued recovery job runs at 09:15Z -> queued job MUST win.
            {"id": "per-beta-slo", "scope": "g-beta", "status": "GREEN", "updated_at": "2026-12-07T09:00:00Z"},
            {"id": "rec-beta-1", "scope": "g-beta", "status": "queued", "run_at": "2026-12-07T09:15:00Z"},
            # Backoff: primary itself is queued with run_at > updated_at + interval_s -> MUST use queued run_at.
            {"id": "per-backoff-slo", "scope": "g-backoff", "status": "queued", "updated_at": "2026-12-07T09:00:00Z", "run_at": "2026-12-07T11:00:00Z"},
        ]

        def _fake_run(cmd, **kwargs):
            col = cmd[2] if len(cmd) > 2 else cmd[-1]
            rows = fake_goals if col == "goals" else ([] if col == "meldungen" else fake_queue)
            return mock.Mock(returncode=0, stdout="\n".join(json.dumps(r) for r in rows) + "\n", stderr="")

        with mock.patch.object(sv.subprocess, "run", side_effect=_fake_run):
            by_id = {g["id"]: g for g in sv.list_goals()}

        self.assertEqual(by_id["g-alpha"]["next_ts"], sv._iso_to_us("2026-12-07T10:00:00Z"))
        self.assertEqual(by_id["g-beta"]["next_ts"], sv._iso_to_us("2026-12-07T09:15:00Z"))
        self.assertEqual(by_id["g-backoff"]["next_ts"], sv._iso_to_us("2026-12-07T11:00:00Z"))
        self.assertEqual(by_id["g-empty"]["next_ts"], 0)
        self.assertIsNone(by_id["g-empty"]["next"])

    def test_list_daemons_sets_next_ts_zero(self):
        sv = _load_schedule_view()
        units_json = json.dumps([{"unit": "octo-chat-daemon.service", "active": "active", "sub": "running"}])
        show_out = "Type=simple\nMainPID=1234\nActiveEnterTimestamp=Mon 2026-12-07 08:00:00 CET\nDescription=Chat\n"

        def _fake_run(cmd, **kwargs):
            if "list-units" in cmd:
                return mock.Mock(returncode=0, stdout=units_json, stderr="")
            return mock.Mock(returncode=0, stdout=show_out, stderr="")

        with mock.patch.object(sv.subprocess, "run", side_effect=_fake_run):
            daemons = sv.list_daemons()

        self.assertEqual(len(daemons), 1)
        self.assertEqual(daemons[0]["next_ts"], 0)


class TestIssue32BoardScheduleUi(unittest.TestCase):
    def test_board_tabs_1_2_and_4_render_v3_goal_next_runs(self):
        node = _find_node()
        self.assertIsNotNone(node, "node binary not found")
        html = BOARD_CORE_JS.read_text(encoding="utf-8")
        fn_render_sched = _extract_js_function(html, "renderSchedule")
        fn_live_areas = _extract_js_function(html, "liveAreas")
        fn_render_reg = _extract_js_function(html, "renderRegister")

        harness = r"""
const dom = {
  "#feedback-wrap": { innerHTML: "" },
  "#sched-summary": { textContent: "" },
  "#sched-filters": { innerHTML: "" },
  "#sched-list": { innerHTML: "" },
  "#stage-filters": { innerHTML: "" },
  "#register-list": { innerHTML: "" },
};
const $ = (sel) => dom[sel] || null;
const esc = (s) => String(s ?? "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");
const fmtCardTime = (s) => String(s || "—");
const window = { __jobRulesMap: {} };
let curLang = "de";
let schedFilter = "all";
let lastQueueStatus = { golden_tests: 3, running: [], aktualisiert: "2026-12-07T09:30:00Z" };
let lastAutonomy = {};

const today = new Date();
const pad = (n) => String(n).padStart(2, "0");
const todayDate = `${today.getFullYear()}-${pad(today.getMonth()+1)}-${pad(today.getDate())}`;
const tomorrow = new Date(today.getTime() + 86400000);
const tomorrowDate = `${tomorrow.getFullYear()}-${pad(tomorrow.getMonth()+1)}-${pad(tomorrow.getDate())}`;
const soon = new Date(today.getTime() + 15 * 60000);
const soonDate = `${soon.getFullYear()}-${pad(soon.getMonth()+1)}-${pad(soon.getDate())}`;
const soonHm = `${pad(soon.getHours())}:${pad(soon.getMinutes())}`;
const later = new Date(today.getTime() + 45 * 60000);
const laterDate = `${later.getFullYear()}-${pad(later.getMonth()+1)}-${pad(later.getDate())}`;
const laterHm = `${pad(later.getHours())}:${pad(later.getMinutes())}`;

let lastSchedule = {
  mail_status: { ok: true, updated_at: today.toISOString(), note: "Inbox sauber" },
  eintraege: [
    {
      id: "goal-soon", job_key: "soon-slo", typ: "goal", rolle: "Area Alpha",
      titel: "🎯 ZIEL: Alpha Goal", zweck: "Alles grün", status: "ok", phase: "idle_green",
      next: `${soonDate} ${soonHm}`, last: `${todayDate} 09:00`, trace: []
    },
    {
      id: "goal-sched", job_key: "sched-slo", typ: "goal", rolle: "Area Beta",
      titel: "🔵 ZIEL: Beta Goal", zweck: "Wartet in Queue", status: "wartet", phase: "scheduled",
      next: `${laterDate} ${laterHm}`, last: `${todayDate} 09:05`, trace: []
    },
    {
      id: "daemon-chat", typ: "daemon", rolle: "System",
      titel: "🟢 Chat Daemon", zweck: "ALIVE", status: "ok",
      next: `${todayDate} 09:30`, last: `${todayDate} 09:30`
    },
    {
      id: "nightly-check", typ: "script", rolle: "System",
      titel: "Nightly Check", zweck: "Check", status: "ok",
      next: `${tomorrowDate} 06:00`, last: `${todayDate} 06:00`
    },
    {
      id: "weekly-ai", typ: "agy", rolle: "Area Gamma",
      titel: "Weekly Review", zweck: "Review", status: "ok",
      next: `${tomorrowDate} 19:00`, last: `${todayDate} 06:00`
    },
  ]
};
""" + fn_render_sched + "\n" + fn_live_areas + "\n" + fn_render_reg + r"""
renderSchedule();
const areas = liveAreas();
renderRegister();
const soonShort = soonDate === todayDate ? soonHm : `${soonDate.slice(5)} ${soonHm}`;
const laterShort = laterDate === todayDate ? laterHm : `${laterDate.slice(5)} ${laterHm}`;
console.log(JSON.stringify({
  soonShort,
  laterShort,
  feedback: dom["#feedback-wrap"].innerHTML,
  filters: dom["#sched-filters"].innerHTML,
  schedList: dom["#sched-list"].innerHTML,
  registerList: dom["#register-list"].innerHTML,
  areas: areas.map(a => ({ rolle: a.rolle, nextRun: a.nextRun })),
}));
"""
        proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=False, timeout=15)
        self.assertEqual(proc.returncode, 0, f"node failed: {proc.stderr}")
        out = json.loads(proc.stdout)

        # Tab 1 footer picks earliest goal (not tomorrow's script timer)
        self.assertIn("Nächster Lauf:", out["feedback"])
        self.assertIn(out["soonShort"], out["feedback"])
        self.assertIn("Area Alpha", out["feedback"])
        self.assertNotIn("Nightly Check", out["feedback"])

        # Tab 1 goal rows show compact ↻ hint for idle_green, not duplicated on scheduled
        self.assertIn(f"↻ {out['soonShort']}", out["feedback"])
        self.assertIn(f"GEPLANT {out['laterShort']}", out["feedback"])
        self.assertNotIn(f"↻ {out['laterShort']}", out["feedback"])

        # Tab 2 liveAreas includes goal.next & renderRegister uses 'nächster Lauf:' and GRÜN
        area_map = {a["rolle"]: a["nextRun"] for a in out["areas"]}
        self.assertTrue(area_map["Area Alpha"].endswith(out["soonShort"]))
        self.assertTrue(area_map["Area Beta"].endswith(out["laterShort"]))
        self.assertIn("nächster Lauf:", out["registerList"])
        self.assertNotIn("nächster Worker:", out["registerList"])
        self.assertIn("GRÜN ▾", out["registerList"])
        self.assertNotIn("0 WORKER", out["registerList"])

        # Tab 4 RADAR badges, yellow status for 'wartet', and Goals filter chip
        self.assertIn("🎯 Goal", out["schedList"])
        self.assertIn("🟢 Daemon", out["schedList"])
        self.assertIn("🤖 KI", out["schedList"])
        self.assertIn("⚙️ Skript", out["schedList"])
        self.assertIn('class="zone gelb">WARTET</span>', out["schedList"])
        self.assertIn("Ziele (2)", out["filters"])


if __name__ == "__main__":
    unittest.main()
