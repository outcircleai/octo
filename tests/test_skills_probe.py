#!/usr/bin/env python3
"""Unit tests for apps/skills/probe.py (model-bound golden-test proofs, drift invalidation, reuse-first)."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core"))
sys.path.insert(0, str(REPO / "apps" / "skills"))

import octo_store  # noqa: E402
import probe as skills_probe  # noqa: E402


class TestSkillsOnboardingAndProbe(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.ws = pathlib.Path(self._td.name) / "octo-workspace"
        self.db_path = pathlib.Path(self._td.name) / "octo.db"
        skills_probe.init_workspace(self.ws)
        self.store = octo_store.OctoStore(db_path=self.db_path)
        self.store.set_doc("system/inventory", {
            "items": [
                {"id": "cli-colab", "status": "connected", "account": "user@example.com"},
                {"id": "cli-gcloud", "status": "disconnected", "account": ""},
            ]
        })

    def tearDown(self) -> None:
        self._td.cleanup()

    def _make_skill(self, slug: str, manifest: dict, *, with_gate: bool = True, with_golden: bool = True) -> pathlib.Path:
        sdir = self.ws / "skills" / slug
        (sdir / "gates").mkdir(parents=True, exist_ok=True)
        (sdir / "golden").mkdir(parents=True, exist_ok=True)
        (sdir / "proofs").mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(f"# {slug}\n", encoding="utf-8")
        if with_gate:
            (sdir / "gates" / "verify.py").write_text("print('ok')\n", encoding="utf-8")
        if with_golden and "golden_test" not in manifest:
            (sdir / "golden" / "sample.bin").write_bytes(b"golden-fixture")
            manifest = dict(manifest)
            manifest["golden_test"] = {
                "task": "Run skill on golden/sample.bin",
                "input_path": "golden/sample.bin",
                "expected_artifact": "out/result.bin",
            }
        (sdir / "skill.json").write_text(json.dumps(manifest), encoding="utf-8")
        return sdir

    def _artifact(self, name: str, data: bytes = b"real-artifact") -> pathlib.Path:
        p = self.ws / "runs" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def test_no_proof_no_green_and_independent_judge_and_known_bad(self) -> None:
        # Claiming verified without proof MUST be RED
        sdir = self._make_skill("fake-verified", {
            "name": "fake-verified",
            "status": "verified",
            "runtime": "local_bins",
            "local_bins": ["python3"],
            "verifier": {
                "types": ["deterministic"],
                "gate_cmd": ["gates/verify.py"],
                "green_criterion": "exit 0",
                "requires_known_bad": False,  # self-exemption must be ignored
            },
        })
        rep1 = skills_probe.probe_workspace(self.ws, self.db_path)
        s1 = rep1["skills"][0]
        self.assertEqual(s1["health"], "RED")
        self.assertFalse(s1["onboarding_ready"])
        self.assertTrue(s1["verifier"]["requires_known_bad"])
        self.assertTrue(any("unverified_claim" in i for i in s1["issues"]))

        art = self._artifact("fake.bin")
        # Proof without independent_judge OR without known_bad_tested MUST still fail
        ok, _ = skills_probe.record_model_proof(
            self.ws, "fake-verified", model="model-a", effort="high", verdict="GREEN",
            artifact_path=art, verifier_types=["deterministic"],
            known_bad_tested=False, independent_judge=False,
        )
        self.assertTrue(ok)
        self.assertEqual(skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "onboard-check", "fake-verified", "--model", "model-a"]), 1)

        # Complete proof with connected auth passes GREEN with real DB, fails closed when DB is missing
        self._make_skill("video-qc", {
            "name": "video-qc",
            "status": "verified",
            "runtime": "colab",
            "local_bins": ["python3"],
            "required_auth": ["cli-colab"],
            "ephemeral_stack": ["colab:L4 (propainter)"],
            "verifier": {
                "types": ["deterministic", "visual_judge"],
                "gate_cmd": ["python3", "gates/verify.py"],
                "green_criterion": "H.264/AAC + before/after visual QC pass",
            },
        })
        ok2, _ = skills_probe.record_model_proof(
            self.ws, "video-qc", model="model-a", effort="high", verdict="GREEN",
            artifact_path=self._artifact("demo_clean.mp4"),
            verifier_types=["deterministic", "visual_judge"],
            known_bad_tested=True, independent_judge=True,
        )
        self.assertTrue(ok2)
        self.assertEqual(skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "onboard-check", "video-qc", "--model", "model-a", "--effort", "high"]), 0)
        # Untested model MUST NOT inherit GREEN from model-a
        self.assertEqual(skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "onboard-check", "video-qc", "--model", "model-weak", "--effort", "low"]), 1)
        # Missing DB fails closed for required_auth
        missing_db = pathlib.Path(self._td.name) / "missing.db"
        self.assertEqual(skills_probe.main(["--workspace", str(self.ws), "--db", str(missing_db), "onboard-check", "video-qc", "--model", "model-a"]), 1)
        rep_no_db = skills_probe.probe_workspace(self.ws, missing_db)
        v_no_db = {s["name"]: s for s in rep_no_db["skills"]}["video-qc"]
        self.assertEqual(v_no_db["health"], "RED")
        self.assertIn("auth_inventory_unavailable:cli-colab", v_no_db["issues"])
        # Editing SKILL.md invalidates skill_sha256 -> proof becomes STALE (YELLOW warning, not RED blocker)
        (sdir.parent / "video-qc" / "SKILL.md").write_text("# video-qc updated\n", encoding="utf-8")
        self.assertEqual(skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "onboard-check", "video-qc", "--model", "model-a"]), 1)
        rep_stale = skills_probe.probe_workspace(self.ws, self.db_path)
        v_stale = {s["name"]: s for s in rep_stale["skills"]}["video-qc"]
        self.assertEqual(v_stale["health"], "YELLOW")
        self.assertIn("stale_proofs", v_stale["warnings"])
        self.assertIn("model-a@high", v_stale["stale_models"])

    def test_venv_package_check_and_gate_cmd_and_golden_validation(self) -> None:
        sdir = self._make_skill("venv-skill", {
            "name": "venv-skill",
            "status": "experimental",
            "runtime": "local_venv",
            "local_venv_packages": ["json", "nonexistent_pkg_xyz_999"],
            "verifier": {"types": ["deterministic"], "gate_cmd": ["python3", "gates/verify.py"], "green_criterion": "ok"},
        })
        vbin = sdir / ".venv" / "bin"
        vbin.mkdir(parents=True)
        (vbin / "python").symlink_to(sys.executable)
        rep = skills_probe.probe_workspace(self.ws, self.db_path)
        s = rep["skills"][0]
        by_pkg = {p["package"]: p for p in s["local_venv_packages"]}
        self.assertTrue(by_pkg["json"]["ok"])
        self.assertFalse(by_pkg["nonexistent_pkg_xyz_999"]["ok"])
        self.assertIn("missing_venv_pkg:nonexistent_pkg_xyz_999", s["issues"])

        # Interpreter-only, flag-only, inline -c/-Ic, and traversal gate_cmd MUST fail closed
        for idx, bad_cmd in enumerate((["python3"], ["python3", "--version"], ["python3", "-c", "print(1)"], ["python3", "-Ic", "print(1)"], ["../outside.py"])):
            self._make_skill(f"bad-gate-{idx}", {
                "name": f"bad-gate-{idx}",
                "status": "experimental",
                "runtime": "local_bins",
                "verifier": {"types": ["deterministic"], "gate_cmd": bad_cmd, "green_criterion": "x"},
            }, with_gate=False)
        # Missing golden_test MUST fail closed
        self._make_skill("no-golden", {
            "name": "no-golden",
            "status": "experimental",
            "runtime": "local_bins",
            "verifier": {"types": ["blind_review"], "green_criterion": "ok"},
        }, with_gate=False, with_golden=False)
        rep_g = skills_probe.probe_workspace(self.ws, self.db_path)
        by_n = {x["name"]: x for x in rep_g["skills"]}
        for idx in range(5):
            self.assertEqual(by_n[f"bad-gate-{idx}"]["health"], "RED", f"Expected RED for bad-gate-{idx}")
        self.assertIn("missing_golden_test", by_n["no-golden"]["issues"])

    def test_blind_review_regressions_fail_closed(self) -> None:
        art = self._artifact("out.bin")
        # 1) Malformed ephemeral_stack must fail closed (RED, onboarding_ready=False)
        self._make_skill("bad-eph", {
            "name": "bad-eph",
            "status": "verified",
            "runtime": "local_bins",
            "ephemeral_stack": "not-a-list",
            "verifier": {"types": ["blind_review"], "green_criterion": "ok"},
        }, with_gate=False)
        skills_probe.record_model_proof(
            self.ws, "bad-eph", model="m1", effort="high", verdict="GREEN",
            artifact_path=art, verifier_types=["blind_review"], known_bad_tested=False, independent_judge=True,
        )
        rep_e = skills_probe.probe_workspace(self.ws, self.db_path)
        s_eph = {s["name"]: s for s in rep_e["skills"]}["bad-eph"]
        self.assertEqual(s_eph["health"], "RED")
        self.assertFalse(s_eph["onboarding_ready"])
        self.assertIn("invalid_list:ephemeral_stack", s_eph["issues"])

        # 2) Mismatched proof filename must NOT overwrite canonical proof & turns skill RED
        s2 = self._make_skill("proof-tamper", {
            "name": "proof-tamper",
            "status": "verified",
            "runtime": "local_bins",
            "verifier": {"types": ["blind_review"], "green_criterion": "ok"},
        }, with_gate=False)
        skills_probe.record_model_proof(
            self.ws, "proof-tamper", model="m1", effort="high", verdict="RED",
            artifact_path=art, verifier_types=["blind_review"], known_bad_tested=False, independent_judge=True,
        )
        # Attacker drops zzz_override.json claiming GREEN for m1@high
        (s2 / "proofs" / "zzz_override.json").write_text(json.dumps({
            "model": "m1", "effort": "high", "verdict": "GREEN",
            "skill_sha256": skills_probe.compute_skill_sha256(s2),
            "verifier_types": ["blind_review"], "checked_artifact": str(art),
            "artifact_sha256": skills_probe._file_sha256(art),
            "independent_judge": True, "known_bad_tested": False, "verified_at": "2026-12-17T12:00:00Z",
        }), encoding="utf-8")
        rep_t = skills_probe.probe_workspace(self.ws, self.db_path)
        s_tamper = {s["name"]: s for s in rep_t["skills"]}["proof-tamper"]
        self.assertEqual(s_tamper["health"], "RED")
        self.assertEqual(s_tamper["verified_models"], [])
        self.assertIn("m1@high", s_tamper["incompatible_models"])
        self.assertTrue(any("proof_filename_mismatch" in i for i in s_tamper["issues"]))

        # 2b) Symlinked proofs/ directory rejected by record_model_proof
        outside = pathlib.Path(self._td.name) / "outside_proofs"
        outside.mkdir()
        s_sym = self._make_skill("sym-proofs", {
            "name": "sym-proofs", "status": "experimental", "runtime": "local_bins",
            "verifier": {"types": ["blind_review"], "green_criterion": "ok"},
        }, with_gate=False)
        (s_sym / "proofs").rmdir()
        (s_sym / "proofs").symlink_to(outside)
        ok_sym, msg_sym = skills_probe.record_model_proof(
            self.ws, "sym-proofs", model="m1", effort="high", verdict="GREEN",
            artifact_path=art, verifier_types=["blind_review"], known_bad_tested=False, independent_judge=True,
        )
        self.assertFalse(ok_sym)
        self.assertIn("proofs_dir_unsafe", msg_sym)

        # 3) Editing a helper/gate file outside gates/ invalidates skill_sha256
        s3 = self._make_skill("custom-dir", {
            "name": "custom-dir", "status": "verified", "runtime": "local_bins",
            "verifier": {"types": ["deterministic"], "gate_cmd": ["python3", "src/check.py"], "green_criterion": "ok"},
        }, with_gate=False)
        (s3 / "src").mkdir()
        (s3 / "src" / "check.py").write_text("print('v1')\n", encoding="utf-8")
        skills_probe.record_model_proof(
            self.ws, "custom-dir", model="m1", effort="high", verdict="GREEN",
            artifact_path=art, verifier_types=["deterministic"], known_bad_tested=True, independent_judge=True,
        )
        self.assertEqual(skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "onboard-check", "custom-dir", "--model", "m1"]), 0)
        (s3 / "src" / "check.py").write_text("print('v2')\n", encoding="utf-8")
        self.assertEqual(skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "onboard-check", "custom-dir", "--model", "m1"]), 1)

        # 4) Goal with invalid model/effort OR invalid model proof must be RED (never YELLOW)
        skills_probe.record_model_proof(
            self.ws, "custom-dir", model="m1", effort="high", verdict="GREEN",
            artifact_path=art, verifier_types=["deterministic"], known_bad_tested=True, independent_judge=True,
        )
        skills_probe.record_model_proof(
            self.ws, "custom-dir", model="m2", effort="low", verdict="GREEN",
            artifact_path=art, verifier_types=["deterministic"], known_bad_tested=False, independent_judge=False,
        )
        g_inv_proof = self.ws / "goals" / "goal-invalid-proof"
        g_inv_proof.mkdir(parents=True)
        (g_inv_proof / "goal.json").write_text(json.dumps({
            "name": "goal-invalid-proof", "model": "m2", "effort": "low",
            "stages": [{"id": "s1", "skill": "custom-dir"}],
        }), encoding="utf-8")
        g_inv_eff = self.ws / "goals" / "goal-invalid-effort"
        g_inv_eff.mkdir(parents=True)
        (g_inv_eff / "goal.json").write_text(json.dumps({
            "name": "goal-invalid-effort", "model": "m1", "effort": "turbo",
            "stages": [{"id": "s1", "skill": "custom-dir"}],
        }), encoding="utf-8")
        rep_4 = skills_probe.probe_workspace(self.ws, self.db_path)
        by_g4 = {g["name"]: g for g in rep_4["goals"]}
        self.assertEqual(by_g4["goal-invalid-proof"]["health"], "RED")
        self.assertIn("skill_model_proof_invalid:custom-dir:m2@low", by_g4["goal-invalid-proof"]["issues"])
        self.assertEqual(by_g4["goal-invalid-effort"]["health"], "RED")
        self.assertIn("invalid_stage_model:custom-dir:m1@turbo", by_g4["goal-invalid-effort"]["issues"])

    def test_goal_model_compatibility_reuse_first_and_scaffold(self) -> None:
        self._make_skill("verified-a", {
            "name": "verified-a",
            "status": "verified",
            "runtime": "local_bins",
            "local_bins": ["python3"],
            "required_auth": ["cli-colab"],
            "verifier": {"types": ["blind_review"], "green_criterion": ">= 85/100 and 0 P0"},
        }, with_gate=False)
        art = self._artifact("review.json")
        # Strong model passes GREEN; weak model fails RED
        skills_probe.record_model_proof(
            self.ws, "verified-a", model="strong-model", effort="high", verdict="GREEN",
            artifact_path=art, verifier_types=["blind_review"], known_bad_tested=False, independent_judge=True,
        )
        skills_probe.record_model_proof(
            self.ws, "verified-a", model="weak-model", effort="low", verdict="RED",
            artifact_path=art, verifier_types=["blind_review"], known_bad_tested=False, independent_judge=True,
            notes="hallucinated flags",
        )
        self._make_skill("old-dep", {
            "name": "old-dep",
            "status": "deprecated",
            "runtime": "local_bins",
            "verifier": {"types": ["blind_review"], "green_criterion": "ok"},
        }, with_gate=False)
        skills_probe.record_model_proof(
            self.ws, "old-dep", model="strong-model", effort="high", verdict="GREEN",
            artifact_path=art, verifier_types=["blind_review"], known_bad_tested=False, independent_judge=True,
        )
        self.assertEqual(skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "onboard-check", "old-dep"]), 1)

        # Goal with verified model -> GREEN; untested model -> YELLOW; incompatible model -> RED
        for gname, gmodel, geff in (
            ("goal-green", "strong-model", "high"),
            ("goal-untested", "other-model", "medium"),
            ("goal-incompat", "weak-model", "low"),
        ):
            gdir = self.ws / "goals" / gname
            gdir.mkdir(parents=True)
            (gdir / "goal.json").write_text(json.dumps({
                "name": gname, "model": gmodel, "effort": geff,
                "stages": [{"id": "s1", "skill": "verified-a"}],
            }), encoding="utf-8")
            (gdir / "run.py").write_text("# thin router\n", encoding="utf-8")

        g_bad = self.ws / "goals" / "shadow-goal"
        (g_bad / ".venv").mkdir(parents=True)
        (g_bad / "goal.json").write_text(json.dumps({
            "name": "shadow-goal",
            "stages": [{"id": "s1", "skill": "nonexistent-shadow"}, {"id": "s2", "skill": "old-dep"}],
        }), encoding="utf-8")
        (g_bad / "run.py").write_text("\n" * 210, encoding="utf-8")

        rep = skills_probe.probe_workspace(self.ws, self.db_path)
        by_s = {s["name"]: s for s in rep["skills"]}
        by_g = {g["name"]: g for g in rep["goals"]}
        self.assertEqual(by_s["verified-a"]["health"], "GREEN")
        self.assertEqual(by_s["verified-a"]["verified_models"], ["strong-model@high"])
        self.assertEqual(by_s["verified-a"]["incompatible_models"], ["weak-model@low"])
        self.assertEqual(by_g["goal-green"]["health"], "GREEN")
        self.assertEqual(by_g["goal-untested"]["health"], "YELLOW")
        self.assertIn("skill_model_untested:verified-a:other-model@medium", by_g["goal-untested"]["warnings"])
        self.assertEqual(by_g["goal-incompat"]["health"], "RED")
        self.assertIn("skill_model_incompatible:verified-a:weak-model@low", by_g["goal-incompat"]["issues"])
        self.assertEqual(by_g["shadow-goal"]["health"], "RED")
        self.assertIn("shadow_venv_in_goal", by_g["shadow-goal"]["issues"])
        self.assertIn("unknown_skill:nonexistent-shadow", by_g["shadow-goal"]["issues"])
        self.assertIn("deprecated_skill:old-dep", by_g["shadow-goal"]["issues"])
        self.assertTrue(any("bloated_goal_router" in i for i in by_g["shadow-goal"]["issues"]))

        # Scaffold supports docker & podman, generates golden_test, defaults to experimental
        ok_bad, _ = skills_probe.scaffold_skill(self.ws, "bad-v", "docker", ["magic_vibes"])
        self.assertFalse(ok_bad)
        ok_new, _ = skills_probe.scaffold_skill(self.ws, "new-skill", "docker", ["deterministic", "visual_judge"])
        self.assertTrue(ok_new)
        manifest = json.loads((self.ws / "skills" / "new-skill" / "skill.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "experimental")
        self.assertTrue(manifest["verifier"]["requires_known_bad"])
        self.assertIn("golden_test", manifest)

    def test_round2_blockers_symlinks_unhashed_gates_corrupt_proof_and_list_items(self) -> None:
        art = self._artifact("r2.bin")
        outside_file = pathlib.Path(self._td.name) / "outside.md"
        outside_file.write_text("# external\n", encoding="utf-8")

        # 1a) Symlinked SKILL.md must be rejected (RED)
        s_sym_md = self._make_skill("sym-md", {
            "name": "sym-md", "status": "verified", "runtime": "local_bins",
            "verifier": {"types": ["blind_review"], "green_criterion": "ok"},
        }, with_gate=False)
        (s_sym_md / "SKILL.md").unlink()
        (s_sym_md / "SKILL.md").symlink_to(outside_file)
        skills_probe.record_model_proof(
            self.ws, "sym-md", model="m1", effort="high", verdict="GREEN",
            artifact_path=art, verifier_types=["blind_review"], known_bad_tested=False, independent_judge=True,
        )

        # 1b) Symlinked skill.json must be rejected (RED)
        s_sym_json = self._make_skill("sym-json", {
            "name": "sym-json", "status": "experimental", "runtime": "local_bins",
            "verifier": {"types": ["blind_review"], "green_criterion": "ok"},
        }, with_gate=False)
        ext_json = pathlib.Path(self._td.name) / "ext_skill.json"
        ext_json.write_text((s_sym_json / "skill.json").read_text(encoding="utf-8"), encoding="utf-8")
        (s_sym_json / "skill.json").unlink()
        (s_sym_json / "skill.json").symlink_to(ext_json)

        # 1c) Symlinked skill directory rejected by probe_workspace, record_model_proof, onboard-check
        (self.ws / "skills" / "alias-skill").symlink_to(s_sym_md)
        ok_alias, _ = skills_probe.record_model_proof(
            self.ws, "alias-skill", model="m1", effort="high", verdict="GREEN",
            artifact_path=art, verifier_types=["blind_review"], known_bad_tested=False, independent_judge=True,
        )
        self.assertFalse(ok_alias)
        self.assertEqual(skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "onboard-check", "alias-skill"]), 1)

        # 2) gate_cmd or golden_test pointing to proofs/ or dotfiles or symlink must fail closed
        s_unhashed = self._make_skill("unhashed-gate", {
            "name": "unhashed-gate", "status": "verified", "runtime": "local_bins",
            "verifier": {"types": ["deterministic"], "gate_cmd": ["python3", "proofs/verify.py"], "green_criterion": "ok"},
            "golden_test": {"task": "t", "input_path": ".hidden/in.bin", "expected_artifact": "out.bin"},
        }, with_gate=False, with_golden=False)
        (s_unhashed / "proofs" / "verify.py").write_text("print('ok')\n", encoding="utf-8")
        (s_unhashed / ".hidden").mkdir()
        (s_unhashed / ".hidden" / "in.bin").write_bytes(b"x")

        # 3) Corrupt proof file missing model/effort (e.g. {}) must turn skill RED even if valid proof exists
        s_corrupt = self._make_skill("corrupt-empty-proof", {
            "name": "corrupt-empty-proof", "status": "verified", "runtime": "local_bins",
            "verifier": {"types": ["blind_review"], "green_criterion": "ok"},
        }, with_gate=False)
        skills_probe.record_model_proof(
            self.ws, "corrupt-empty-proof", model="m1", effort="high", verdict="GREEN",
            artifact_path=art, verifier_types=["blind_review"], known_bad_tested=False, independent_judge=True,
        )
        (s_corrupt / "proofs" / "broken.json").write_text("{}", encoding="utf-8")

        # 4) Non-string items in required_auth / local_bins must fail closed
        self._make_skill("bad-list-items", {
            "name": "bad-list-items", "status": "verified", "runtime": "local_bins",
            "local_bins": [123],
            "required_auth": [{"id": "cli-colab"}],
            "verifier": {"types": ["blind_review"], "green_criterion": "ok"},
        }, with_gate=False)
        skills_probe.record_model_proof(
            self.ws, "bad-list-items", model="m1", effort="high", verdict="GREEN",
            artifact_path=art, verifier_types=["blind_review"], known_bad_tested=False, independent_judge=True,
        )

        # Symlinked goal.json & symlinked goal dir
        g_sym_json = self.ws / "goals" / "sym-goal-json"
        g_sym_json.mkdir(parents=True)
        ext_gjson = pathlib.Path(self._td.name) / "ext_goal.json"
        ext_gjson.write_text(json.dumps({"name": "sym-goal-json", "stages": []}), encoding="utf-8")
        (g_sym_json / "goal.json").symlink_to(ext_gjson)
        (self.ws / "goals" / "alias-goal").symlink_to(g_sym_json)

        rep = skills_probe.probe_workspace(self.ws, self.db_path)
        by_s = {s["name"]: s for s in rep["skills"]}
        by_g = {g["name"]: g for g in rep["goals"]}
        self.assertEqual(by_s["sym-md"]["health"], "RED")
        self.assertIn("symlink_SKILL.md", by_s["sym-md"]["issues"])
        self.assertEqual(by_s["sym-json"]["health"], "RED")
        self.assertIn("symlink_skill.json", by_s["sym-json"]["issues"])
        self.assertEqual(by_s["alias-skill"]["health"], "RED")
        self.assertIn("symlink_skill_dir", by_s["alias-skill"]["issues"])
        self.assertEqual(by_s["unhashed-gate"]["health"], "RED")
        self.assertIn("missing_gate_file:proofs/verify.py", by_s["unhashed-gate"]["issues"])
        self.assertIn("missing_golden_input:.hidden/in.bin", by_s["unhashed-gate"]["issues"])
        self.assertEqual(by_s["corrupt-empty-proof"]["health"], "RED")
        self.assertTrue(any("proof_invalid_identity" in i for i in by_s["corrupt-empty-proof"]["issues"]))
        self.assertEqual(skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "onboard-check", "corrupt-empty-proof", "--model", "m1"]), 1)
        self.assertEqual(by_s["bad-list-items"]["health"], "RED")
        self.assertIn("invalid_list_item:local_bins", by_s["bad-list-items"]["issues"])
        self.assertIn("invalid_list_item:required_auth", by_s["bad-list-items"]["issues"])
        self.assertEqual(by_g["sym-goal-json"]["health"], "RED")
        self.assertIn("symlink_goal.json", by_g["sym-goal-json"]["issues"])
        self.assertEqual(by_g["alias-goal"]["health"], "RED")
        self.assertIn("symlink_goal_dir", by_g["alias-goal"]["issues"])

    def test_publish_skills_catalog_and_board_bootstrap(self) -> None:
        from board.app import BoardApp
        from board.store import SQLiteBoardStore

        self._make_skill("demo-pub", {
            "name": "demo-pub",
            "status": "experimental",
            "runtime": "local_bins",
            "local_bins": ["python3"],
            "verifier": {"types": ["deterministic"], "gate_cmd": ["python3", "gates/verify.py"], "green_criterion": "ok"},
        })
        rc = skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "--publish", "probe"])
        self.assertEqual(rc, 0)
        doc = self.store.get_doc("system/skills")
        self.assertIsNotNone(doc)
        assert doc is not None
        self.assertEqual(doc["summary"]["total"], 1)
        self.assertEqual(doc["items"][0]["name"], "demo-pub")
        self.assertEqual(doc["items"][0]["health"], "YELLOW")
        # Also verify `--publish` without subcommand and `probe --publish`
        self.store.delete_doc("system/skills")
        self.assertEqual(skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "--publish"]), 0)
        self.assertIsNotNone(self.store.get_doc("system/skills"))
        self.store.delete_doc("system/skills")
        self.assertEqual(skills_probe.main(["--workspace", str(self.ws), "--db", str(self.db_path), "probe", "--publish"]), 0)
        self.assertIsNotNone(self.store.get_doc("system/skills"))

        app = BoardApp(SQLiteBoardStore(core_store=self.store), secret=b"test-secret")
        tok = app.sign_session("owner")
        captured: dict[str, object] = {}

        def _sr(status: str, headers: list[tuple[str, str]]) -> None:
            captured["status"] = status

        raw = b"".join(app({
            "REQUEST_METHOD": "GET", "PATH_INFO": "/api/bootstrap", "wsgi.url_scheme": "https",
            "HTTP_HOST": "example.test", "HTTP_COOKIE": f"octo_sess={tok}",
        }, _sr))
        self.assertEqual(captured["status"], "200 OK")
        boot = json.loads(raw.decode("utf-8"))
        self.assertEqual(len(boot["skills"]["items"]), 1)
        self.assertEqual(boot["skills"]["items"][0]["name"], "demo-pub")
        html_txt = (REPO / "board" / "static" / "board.html").read_text(encoding="utf-8")
        self.assertIn('id="sec-skills"', html_txt)
        self.assertIn('id="panel-skills"', html_txt)

    def test_bloated_skill_total_is_advisory_warning_not_red_blocker(self) -> None:
        sdir = self._make_skill("big-skill", {
            "name": "big-skill",
            "status": "experimental",
            "runtime": "local_bins",
            "local_bins": ["python3"],
            "verifier": {"types": ["deterministic"], "gate_cmd": ["gates/verify.py"], "green_criterion": "exit 0"},
        })
        big_py = sdir / "scripts" / "big.py"
        big_py.parent.mkdir(parents=True, exist_ok=True)
        big_py.write_text("\n".join(f"X_{i} = {i}" for i in range(skills_probe.MAX_SKILL_TOTAL_LOC + 10)) + "\n", encoding="utf-8")
        rep = skills_probe.probe_workspace(self.ws, self.db_path)
        sk = next(s for s in rep["skills"] if s["name"] == "big-skill")
        self.assertEqual(sk["health"], "YELLOW")
        self.assertFalse(any("bloated_skill_total" in i for i in sk["issues"]), sk["issues"])
        self.assertTrue(any("bloated_skill_total" in w for w in sk["warnings"]), sk["warnings"])

    def test_standalone_goal_without_skill_stages_requires_router(self) -> None:
        gdir = self.ws / "goals" / "direct-check"
        gdir.mkdir(parents=True, exist_ok=True)
        (gdir / "goal.json").write_text(json.dumps({"name": "direct-check", "standalone": True, "stages": []}), encoding="utf-8")
        rep_missing = skills_probe.probe_workspace(self.ws, self.db_path)
        g1 = next(g for g in rep_missing["goals"] if g["name"] == "direct-check")
        self.assertEqual(g1["health"], "RED")
        self.assertIn("missing_goal_router", g1["issues"])
        (gdir / "run.py").write_text("print('ok')\n", encoding="utf-8")
        rep_ok = skills_probe.probe_workspace(self.ws, self.db_path)
        g2 = next(g for g in rep_ok["goals"] if g["name"] == "direct-check")
        self.assertEqual(g2["health"], "GREEN")
        self.assertEqual(g2["issues"], [])


if __name__ == "__main__":
    unittest.main()
