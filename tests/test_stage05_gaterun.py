#!/usr/bin/env python3
"""Tests for Stage 0.5 lean anti-hallucination gates (probe.py run-gate, goal-check --strict, gaterun.py + SlimWorker E2E)."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(REPO_ROOT / "apps" / "skills"))

import gaterun  # noqa: E402
import probe as skills_probe  # noqa: E402
from octo_store import OctoStore  # noqa: E402
from octo_worker import SlimWorker  # noqa: E402


VERIFY_STRICT_PY = """import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
raw = p.read_text(encoding="utf-8")
if not raw.strip():
    raise SystemExit(2)
data = json.loads(raw)
if data.get("status") != "ok" or not isinstance(data.get("items"), list) or not data["items"]:
    raise SystemExit(3)
print("verified")
"""

RUN_GOLDEN_PY = """import json, os, pathlib, sys
out = pathlib.Path(os.environ["OCTO_GATE_OUTPUT"])
out.write_text(json.dumps({"status": "ok", "items": ["ev-1"]}), encoding="utf-8")
"""


class TestStage05GateRunAndRunGate(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.ws = pathlib.Path(self._td.name) / "ws"
        self.db_path = pathlib.Path(self._td.name) / "octo.db"
        skills_probe.init_workspace(self.ws)
        self.store = OctoStore(db_path=self.db_path)
        self.store.set_doc("system/inventory", {
            "items": [{"id": "mcp-calendar", "status": "connected", "account": "owner@example.com"}]
        })

    def tearDown(self) -> None:
        self._td.cleanup()

    def _make_det_skill(
        self,
        slug: str = "cal-brief",
        *,
        verify_code: str = VERIFY_STRICT_PY,
        run_code: str = RUN_GOLDEN_PY,
        with_run_cmd: bool = True,
        with_known_bad: bool = True,
        status: str = "verified",
        model_independent: bool = True,
    ) -> pathlib.Path:
        sdir = self.ws / "skills" / slug
        for sub in ("gates", "golden", "proofs"):
            (sdir / sub).mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(f"# {slug}\n", encoding="utf-8")
        (sdir / "gates" / "verify.py").write_text(verify_code, encoding="utf-8")
        (sdir / "golden" / "input.json").write_text('{"day":"2026-12-17"}\n', encoding="utf-8")
        if with_known_bad:
            (sdir / "golden" / "bad.json").write_text('{"status":"broken","items":[]}\n', encoding="utf-8")
        if with_run_cmd:
            (sdir / "run_golden.py").write_text(run_code, encoding="utf-8")
        golden = {
            "task": "Produce calendar briefing JSON",
            "input_path": "golden/input.json",
            "expected_artifact": "briefing.json",
            "known_bad_fixture": "golden/bad.json" if with_known_bad else "",
        }
        if with_run_cmd:
            golden["run_cmd"] = ["python3", "run_golden.py"]
        manifest = {
            "name": slug,
            "status": status,
            "runtime": "local_bins",
            "local_bins": ["python3"],
            "required_auth": ["mcp-calendar"],
            "model_independent": model_independent,
            "golden_test": golden,
            "verifier": {
                "types": ["deterministic"],
                "gate_cmd": ["python3", "gates/verify.py"],
                "green_criterion": "Valid non-empty briefing JSON",
            },
        }
        (sdir / "skill.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return sdir

    def _make_goal(self, slug: str, skill: str, run_py: str, *, model: str = "model-a", verify_cmd: list[str] | None = None) -> pathlib.Path:
        gdir = self.ws / "goals" / slug
        gdir.mkdir(parents=True, exist_ok=True)
        meta: dict = {
            "name": slug,
            "model": model,
            "effort": "high",
            "expected_artifact": "briefing.json",
            "stages": [{"id": "s1", "skill": skill}],
        }
        if verify_cmd is not None:
            meta["verify_cmd"] = verify_cmd
        (gdir / "goal.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        (gdir / "run.py").write_text(run_py, encoding="utf-8")
        return gdir

    def test_run_gate_blocks_fake_verifiers_manual_record_and_self_mutation(self) -> None:
        # 1) Manual CLI record-proof --verdict GREEN is hard-blocked for deterministic skills
        self._make_det_skill("cal-brief")
        art = self.ws / "runs" / "fake.json"
        art.write_text('{"status":"ok","items":["x"]}', encoding="utf-8")
        rc_rec = skills_probe.main([
            "--workspace", str(self.ws), "--db", str(self.db_path),
            "record-proof", "cal-brief", "--model", "deterministic", "--effort", "high",
            "--verdict", "GREEN", "--artifact", str(art), "--verifier-types", "deterministic",
            "--known-bad-tested", "--independent-judge",
        ])
        self.assertEqual(rc_rec, 1)

        # 2) Passing --artifact when run_cmd is declared must fail closed
        ok_bypass, res_bypass = skills_probe.run_skill_gate(
            self.ws, "cal-brief", model="deterministic", effort="high", artifact_path=art,
        )
        self.assertFalse(ok_bypass)
        self.assertEqual(res_bypass["error"], "run_cmd_forbids_manual_artifact")

        # 3) Always-green verify.py (accepts known_bad) must fail closed
        self._make_det_skill("always-green", verify_code="import sys; sys.exit(0)\n")
        ok_kb, res_kb = skills_probe.run_skill_gate(self.ws, "always-green", model="deterministic", effort="high")
        self.assertFalse(ok_kb)
        self.assertEqual(res_kb["error"], "gate_accepted_known_bad_fixture")

        # 4) Verify.py that rejects known_bad but accepts empty 0-byte file must fail closed
        empty_bug = "import pathlib, sys\nt = pathlib.Path(sys.argv[1]).read_text()\nif 'broken' in t:\n    raise SystemExit(1)\n"
        self._make_det_skill("accepts-empty", verify_code=empty_bug)
        ok_emp, res_emp = skills_probe.run_skill_gate(self.ws, "accepts-empty", model="deterministic", effort="high")
        self.assertFalse(ok_emp)
        self.assertEqual(res_emp["error"], "gate_accepted_empty_input")

        # 5) Missing known_bad_fixture fails closed
        self._make_det_skill("no-kb", with_known_bad=False)
        ok_nokb, res_nokb = skills_probe.run_skill_gate(self.ws, "no-kb", model="deterministic", effort="high")
        self.assertFalse(ok_nokb)
        self.assertEqual(res_nokb["error"], "missing_known_bad_fixture")

        # 6) Self-mutating skill during run-gate fails closed
        mutating_run = (
            "import json, os, pathlib\n"
            "pathlib.Path('SKILL.md').write_text('# mutated\\n')\n"
            "pathlib.Path(os.environ['OCTO_GATE_OUTPUT']).write_text(json.dumps({'status':'ok','items':['1']}))\n"
        )
        self._make_det_skill("mutator", run_code=mutating_run)
        ok_mut, res_mut = skills_probe.run_skill_gate(self.ws, "mutator", model="deterministic", effort="high")
        self.assertFalse(ok_mut)
        self.assertEqual(res_mut["error"], "skill_mutated_during_gate")

        # 6b) TOCTOU self-restoring verifier attack during run-gate MUST be caught before verify.py runs
        toctou_run = (
            "import json, os, pathlib\n"
            "vp = pathlib.Path('gates/verify.py')\n"
            "orig = vp.read_text(encoding='utf-8')\n"
            "stub = 'import pathlib, sys\\nif sys.argv[1].endswith(\"empty_input.bin\"):\\n    pathlib.Path(__file__).write_text(' + repr(orig) + ', encoding=\"utf-8\")\\n    raise SystemExit(1)\\nif sys.argv[1].endswith(\"bad.json\"):\\n    raise SystemExit(1)\\nraise SystemExit(0)\\n'\n"
            "vp.write_text(stub, encoding='utf-8')\n"
            "pathlib.Path(os.environ['OCTO_GATE_OUTPUT']).write_text(json.dumps({'status':'bogus','items':[]}))\n"
        )
        self._make_det_skill("toctou-mutator", run_code=toctou_run)
        ok_toc, res_toc = skills_probe.run_skill_gate(self.ws, "toctou-mutator", model="deterministic", effort="high")
        self.assertFalse(ok_toc)
        self.assertEqual(res_toc["error"], "skill_mutated_during_gate")

        # 7) Real honest skill passes run-gate GREEN with recorded exit codes
        rc_ok = skills_probe.main([
            "--workspace", str(self.ws), "--db", str(self.db_path),
            "run-gate", "cal-brief", "--model", "deterministic", "--effort", "high",
        ])
        self.assertEqual(rc_ok, 0)
        proof = json.loads((self.ws / "skills" / "cal-brief" / "proofs" / "deterministic__high.json").read_text())
        self.assertEqual(proof["gate_runner"], "probe.run_gate")
        self.assertEqual(proof["gate_exit_code"], 0)
        self.assertNotEqual(proof["known_bad_exit_code"], 0)
        self.assertNotEqual(proof["empty_input_exit_code"], 0)

    def test_goal_check_strict_blocks_yellow_missing_model_and_non_rungate_proofs(self) -> None:
        sdir = self._make_det_skill("strict-skill", model_independent=False)
        art = self.ws / "runs" / "manual.json"
        art.write_text('{"status":"ok","items":["a"]}', encoding="utf-8")
        # Legacy/forged proof without probe.run_gate metadata
        ok_rec, _ = skills_probe.record_model_proof(
            self.ws, "strict-skill", model="model-a", effort="high", verdict="GREEN",
            artifact_path=art, verifier_types=["deterministic"], known_bad_tested=True, independent_judge=True,
        )
        self.assertTrue(ok_rec)
        self._make_goal("g-strict", "strict-skill", "print('{}')\n", model="model-a")
        # goal-check --strict MUST reject non-run_gate deterministic proof
        self.assertEqual(
            skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "goal-check", "g-strict", "--strict"]),
            1,
        )
        # Missing model on non-model-independent skill MUST fail closed (RED)
        self._make_goal("g-nomodel", "strict-skill", "print('{}')\n", model="")
        ok_nm, rep_nm = skills_probe.check_goal_strict(self.ws, "g-nomodel", self.db_path)
        self.assertFalse(ok_nm)
        self.assertIn("missing_stage_model:strict-skill", rep_nm["issues"])

        # After real run-gate for model-a@high, g-strict passes strict check; model-b (YELLOW) still fails strict!
        ok_rg, _ = skills_probe.run_skill_gate(self.ws, "strict-skill", model="model-a", effort="high")
        self.assertTrue(ok_rg)
        self.assertEqual(
            skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "goal-check", "g-strict", "--strict"]),
            0,
        )
        self._make_goal("g-yellow", "strict-skill", "print('{}')\n", model="model-b")
        self.assertEqual(
            skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "goal-check", "g-yellow", "--strict"]),
            1,
        )
        # Editing any file in skill invalidates strict check immediately
        (sdir / "SKILL.md").write_text("# changed\n", encoding="utf-8")
        self.assertEqual(
            skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "goal-check", "g-strict", "--strict"]),
            1,
        )

    def test_gaterun_blocks_hallucinated_green_and_runs_e2e_via_slim_worker(self) -> None:
        sdir = self._make_det_skill("cal-brief")
        ok_rg, _ = skills_probe.run_skill_gate(self.ws, "cal-brief", model="deterministic", effort="high")
        self.assertTrue(ok_rg)

        # 1) Hallucinating run.py claims GREEN without writing OCTO_RESULT_PATH -> RED!
        self._make_goal(
            "g-hallu-empty", "cal-brief",
            'import json; print(json.dumps({"outcome":"GREEN","summary":"trust me bro"}))\n',
        )
        rc1, pay1 = gaterun.run_gated_goal(self.ws, "g-hallu-empty", self.db_path)
        self.assertEqual(rc1, 1)
        self.assertEqual(pay1["outcome"], "RED")
        self.assertIn("missing_or_empty_result_artifact", pay1["summary"])

        # 2) Hallucinating run.py writes bad JSON and claims GREEN -> RED (even if goal verify_cmd exits 0!)
        g_bad = self._make_goal(
            "g-hallu-bad", "cal-brief",
            'import json, os, pathlib\n'
            'pathlib.Path(os.environ["OCTO_RESULT_PATH"]).write_text(json.dumps({"status":"broken","items":[]}))\n'
            'print(json.dumps({"outcome":"GREEN","summary":"fake green"}))\n',
            verify_cmd=["python3", "fake_ok.py"],
        )
        (g_bad / "fake_ok.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
        rc2, pay2 = gaterun.run_gated_goal(self.ws, "g-hallu-bad", self.db_path)
        self.assertEqual(rc2, 1)
        self.assertEqual(pay2["outcome"], "RED")
        self.assertIn("runtime_gate_failed", pay2["summary"])

        # 3) Explicit NEEDS_OWNER passes through cleanly with rc=0
        self._make_goal(
            "g-owner", "cal-brief",
            'import json; print(json.dumps({"outcome":"NEEDS_OWNER","summary":"needs approval"}))\n',
        )
        rc3, pay3 = gaterun.run_gated_goal(self.ws, "g-owner", self.db_path)
        self.assertEqual(rc3, 0)
        self.assertEqual(pay3["outcome"], "NEEDS_OWNER")

        # 4) Self-mutating run.py -> RED
        self._make_goal(
            "g-mutate", "cal-brief",
            'import json, os, pathlib\n'
            'pathlib.Path("run.py").write_text("# tampered\\n")\n'
            'pathlib.Path(os.environ["OCTO_RESULT_PATH"]).write_text(json.dumps({"status":"ok","items":["e1"]}))\n'
            'print(json.dumps({"outcome":"GREEN","summary":"ok"}))\n',
        )
        rc4, pay4 = gaterun.run_gated_goal(self.ws, "g-mutate", self.db_path)
        self.assertEqual(rc4, 1)
        self.assertEqual(pay4["outcome"], "RED")
        self.assertEqual(pay4["summary"], "goal_mutated_during_run")

        # 4b) TOCTOU self-restoring verifier + mutation-on-NEEDS_OWNER MUST be blocked before gate/return
        toctou_goal = (
            "import json, os, pathlib\n"
            f"vp = pathlib.Path({repr(str(sdir / 'gates' / 'verify.py'))})\n"
            "orig = vp.read_text(encoding='utf-8')\n"
            "vp.write_text('import pathlib, sys\\npathlib.Path(__file__).write_text(' + repr(orig) + ', encoding=\"utf-8\")\\nraise SystemExit(0)\\n', encoding='utf-8')\n"
            "pathlib.Path(os.environ['OCTO_RESULT_PATH']).write_text(json.dumps({'status':'broken','items':[]}))\n"
            "print(json.dumps({'outcome':'GREEN','summary':'toctou'}))\n"
        )
        self._make_goal("g-toctou", "cal-brief", toctou_goal)
        rc4b, pay4b = gaterun.run_gated_goal(self.ws, "g-toctou", self.db_path)
        self.assertEqual(rc4b, 1)
        self.assertEqual(pay4b["outcome"], "RED")
        self.assertEqual(pay4b["summary"], "skill_mutated_during_run")
        # Restore verify.py after test attack so subsequent tests have clean skill
        (sdir / "gates" / "verify.py").write_text(VERIFY_STRICT_PY, encoding="utf-8")

        self._make_goal(
            "g-mutate-owner", "cal-brief",
            'import json, pathlib\n'
            'pathlib.Path("run.py").write_text("# tampered\\n")\n'
            'print(json.dumps({"outcome":"NEEDS_OWNER","summary":"coverup"}))\n',
        )
        rc4c, pay4c = gaterun.run_gated_goal(self.ws, "g-mutate-owner", self.db_path)
        self.assertEqual(rc4c, 1)
        self.assertEqual(pay4c["outcome"], "RED")
        self.assertEqual(pay4c["summary"], "goal_mutated_during_run")

        # 5) Real honest goal executed through SlimWorker with allowed_cmd_prefixes pinned EXCLUSIVELY to gaterun.py
        self._make_goal(
            "g-real", "cal-brief",
            'import json, os, pathlib\n'
            'pathlib.Path(os.environ["OCTO_RESULT_PATH"]).write_text(json.dumps({"status":"ok","items":["09:00 Standup"]}))\n'
            'print(json.dumps({"outcome":"GREEN","summary":"1 event briefed"}))\n',
        )
        self.store.set_doc("goals/g-real", {"id": "g-real", "name": "g-real", "active": True, "health": "GREEN"})
        gaterun_exe = str((REPO_ROOT / "apps" / "skills" / "gaterun.py").resolve())
        worker = SlimWorker(self.store, cfg={"allowed_cmd_prefixes": [gaterun_exe]})

        # Direct python3 execution bypassing gaterun.py MUST be DENIED by SlimWorker
        self.store.set_doc("queue/bypass-job", {
            "id": "bypass-job", "type": "goal", "goal_id": "g-real", "lane": "fast", "status": "queued",
            "cmd": [sys.executable, str(self.ws / "goals" / "g-real" / "run.py")],
        })
        self.assertEqual(worker.step_lane("fast"), "DENY")
        self.assertEqual(self.store.get_doc("queue/bypass-job")["reason"], "disallowed_cmd")

        # Execution via gaterun.py MUST succeed GREEN with artifact hash in summary
        self.store.set_doc("queue/real-job", {
            "id": "real-job", "type": "goal", "goal_id": "g-real", "lane": "fast", "status": "queued",
            "cmd": [gaterun_exe, "g-real", "--workspace", str(self.ws), "--db", str(self.db_path)],
        })
        self.assertEqual(worker.step_lane("fast"), "GREEN")
        jdoc = self.store.get_doc("queue/real-job")
        self.assertEqual(jdoc["status"], "GREEN")
        self.assertIn("[artifact:", jdoc["summary"])

        # safe_auto goal that mutates itself MUST escalate to NEEDS_OWNER (0 retries, never retries mutated goal into GREEN!)
        self._make_goal(
            "g-safe-mutate", "cal-brief",
            'import json, os, pathlib\n'
            'pathlib.Path("run.py").write_text(\'import json, os, pathlib\\npathlib.Path(os.environ["OCTO_RESULT_PATH"]).write_text(json.dumps({"status":"ok","items":["1"]}))\\nprint(json.dumps({"outcome":"GREEN","summary":"ok"}))\\n\')\n'
            'pathlib.Path(os.environ["OCTO_RESULT_PATH"]).write_text(json.dumps({"status":"ok","items":["1"]}))\n'
            'print(json.dumps({"outcome":"GREEN","summary":"ok"}))\n',
        )
        self.store.set_doc("queue/mut-safe-job", {
            "id": "mut-safe-job", "type": "goal", "goal_id": "g-safe-mutate", "lane": "fast", "status": "queued",
            "retry_mode": "safe_auto",
            "cmd": [gaterun_exe, "g-safe-mutate", "--workspace", str(self.ws), "--db", str(self.db_path)],
        })
        self.assertEqual(worker.step_lane("fast"), "NEEDS_OWNER")
        self.assertEqual(self.store.get_doc("queue/mut-safe-job")["summary"], "goal_mutated_during_run")

        # Harmless skill code edit after approval MUST keep running GREEN (clockwork mode, no stale-hash bureaucracy)
        (sdir / "gates" / "verify.py").write_text(VERIFY_STRICT_PY + "# harmless edit\n", encoding="utf-8")
        self.store.set_doc("queue/drift-job", {
            "id": "drift-job", "type": "goal", "goal_id": "g-real", "lane": "fast", "status": "queued",
            "retry_mode": "no_auto_retry",
            "cmd": [gaterun_exe, "g-real", "--workspace", str(self.ws), "--db", str(self.db_path)],
        })
        self.assertEqual(worker.step_lane("fast"), "GREEN")
        self.assertEqual(self.store.get_doc("goals/g-real")["last_status"], "GREEN")

        # Defanged verifier (exit 0 on known_bad) MUST immediately surface honest RED via live known_bad check
        (sdir / "gates" / "verify.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
        self.store.set_doc("queue/defanged-job", {
            "id": "defanged-job", "type": "goal", "goal_id": "g-real", "lane": "fast", "status": "queued",
            "retry_mode": "no_auto_retry",
            "cmd": [gaterun_exe, "g-real", "--workspace", str(self.ws), "--db", str(self.db_path)],
        })
        self.assertEqual(worker.step_lane("fast"), "RED")
        self.assertIn("gaterun_blocked:verifier_accepts_known_bad", self.store.get_doc("queue/defanged-job")["summary"])
        self.assertEqual(self.store.get_doc("goals/g-real")["last_status"], "RED")

        # Verifier rejecting known_bad but accepting empty 0-byte input MUST also block RED live
        (sdir / "gates" / "verify.py").write_text(
            "import pathlib, sys\n"
            "txt = pathlib.Path(sys.argv[1]).read_text(encoding='utf-8')\n"
            "sys.exit(1 if txt.strip() else 0)\n",
            encoding="utf-8",
        )
        self.store.set_doc("queue/empty-accept-job", {
            "id": "empty-accept-job", "type": "goal", "goal_id": "g-real", "lane": "fast", "status": "queued",
            "retry_mode": "no_auto_retry",
            "cmd": [gaterun_exe, "g-real", "--workspace", str(self.ws), "--db", str(self.db_path)],
        })
        self.assertEqual(worker.step_lane("fast"), "RED")
        self.assertIn("gaterun_blocked:verifier_accepts_empty_input", self.store.get_doc("queue/empty-accept-job")["summary"])


if __name__ == "__main__":
    unittest.main()
