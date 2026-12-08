"""Unit tests for skills/closed-loop-agentic-engineering/scripts/flight_recorder.py."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "skills"
    / "closed-loop-agentic-engineering"
    / "scripts"
    / "flight_recorder.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("flight_recorder", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


FR = _load_module()


def _run_cli(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = FR.main(argv)
    return rc, json.loads(buf.getvalue())


class FlightRecorderV2Tests(unittest.TestCase):
    def test_freeze_spec_backward_compatible_without_gates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = root / "spec.json"
            log = root / "flight_recorder.jsonl"
            spec.write_text('{"safety_factor": 2.0}\n', encoding="utf-8")

            rc, rec = _run_cli(["freeze-spec", "--spec", str(spec), "--log", str(log)])
            self.assertEqual(rc, 0)
            self.assertEqual(rec["event"], "SPEC_FREEZE")
            self.assertIn("sha256", rec["meta"])
            self.assertNotIn("gates_sha256", rec["meta"])
            self.assertNotIn("bundle_sha256", rec["meta"])

            vrc, vres = _run_cli(["verify-freeze", "--spec", str(spec), "--log", str(log)])
            self.assertEqual(vrc, 0)
            self.assertTrue(vres["ok"])

    def test_freeze_and_verify_spec_with_gates_detects_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = root / "spec.json"
            gates = root / "gates"
            gates.mkdir()
            gate_a = gates / "check_stress.py"
            pycache = gates / "__pycache__"
            pycache.mkdir()
            (pycache / "check_stress.cpython-312.pyc").write_bytes(b"pyc-bytes")
            log = root / "flight_recorder.jsonl"

            spec.write_text('{"buckling_min": 3.0}\n', encoding="utf-8")
            gate_a.write_text("assert buckling >= 3.0\n", encoding="utf-8")

            rc, rec = _run_cli([
                "freeze-spec",
                "--spec", str(spec),
                "--gates", str(gates),
                "--log", str(log),
            ])
            self.assertEqual(rc, 0)
            self.assertIn("bundle_sha256", rec["meta"])
            self.assertEqual(len(rec["meta"]["gates_sha256"]), 1)

            # Unmodified -> PASS
            vrc, vres = _run_cli([
                "verify-freeze",
                "--spec", str(spec),
                "--gates", str(gates),
                "--log", str(log),
            ])
            self.assertEqual(vrc, 0)
            self.assertTrue(vres["ok"])

            # Known-bad tamper on gate file -> FAIL
            gate_a.write_text("assert buckling >= 1.5  # weakened!\n", encoding="utf-8")
            vrc2, vres2 = _run_cli([
                "verify-freeze",
                "--spec", str(spec),
                "--gates", str(gates),
                "--log", str(log),
            ])
            self.assertEqual(vrc2, 1)
            self.assertFalse(vres2["ok"])
            self.assertEqual(vres2["error"], "bundle_sha256_mismatch")

            # Missing --gates when bundle freeze exists -> FAIL closed
            vrc3, vres3 = _run_cli([
                "verify-freeze",
                "--spec", str(spec),
                "--log", str(log),
            ])
            self.assertEqual(vrc3, 1)
            self.assertEqual(vres3["error"], "gates_required_for_bundle_verification")

    def test_freeze_empty_gate_dir_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = root / "spec.json"
            empty_gates = root / "gates"
            empty_gates.mkdir()
            spec.write_text("{}\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                FR.collect_gate_hashes([empty_gates])

    def test_refusal_record_inherits_spec_and_bundle_and_writes_standalone_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = root / "spec.json"
            gates = root / "gates"
            gates.mkdir()
            (gates / "gate.py").write_text("assert True\n", encoding="utf-8")
            solver_dat = root / "solver.dat"
            solver_dat.write_text("BUCKLING FACTOR = 2.36\n", encoding="utf-8")
            log = root / "flight_recorder.jsonl"
            out_json = root / "refusal_record.json"
            spec.write_text('{"buckling_min": 3.0}\n', encoding="utf-8")

            _, freeze_rec = _run_cli([
                "freeze-spec",
                "--spec", str(spec),
                "--gates", str(gates),
                "--log", str(log),
            ])
            rc, ref = _run_cli([
                "refusal",
                "--log", str(log),
                "--loop", "3",
                "--bound", "buckling_margin",
                "--measured", "2.36",
                "--required", ">= 3.0",
                "--reason", "unsolvable within frozen shell spec",
                "--artifact", str(solver_dat),
                "--out", str(out_json),
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(ref["event"], "HARD_REFUSAL")
            self.assertEqual(ref["meta"]["spec_sha256"], freeze_rec["meta"]["sha256"])
            self.assertEqual(ref["meta"]["bundle_sha256"], freeze_rec["meta"]["bundle_sha256"])
            self.assertEqual(ref["meta"]["loop"], 3)
            self.assertEqual(ref["meta"]["bound"], "buckling_margin")
            self.assertEqual(ref["meta"]["measured"], "2.36")
            self.assertEqual(ref["meta"]["required"], ">= 3.0")
            self.assertEqual(len(ref["meta"]["artifacts"]), 1)
            self.assertEqual(ref["meta"]["artifacts"][0]["sha256"], FR.sha256_file(solver_dat))

            standalone = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(standalone, ref)

            _, summary = _run_cli(["summary", "--log", str(log)])
            self.assertEqual(summary["hard_refusals_count"], 1)
            self.assertEqual(summary["latest_hard_refusal"]["meta"]["bound"], "buckling_margin")

    def test_refusal_fails_closed_without_spec_sha_or_freeze(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "flight_recorder.jsonl"
            with self.assertRaises(ValueError):
                FR.main([
                    "refusal",
                    "--log", str(log),
                    "--loop", "1",
                    "--bound", "stress",
                    "--measured", "500",
                    "--required", "<= 250",
                ])

    def test_refusal_explicit_different_spec_sha_does_not_attach_stale_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = root / "spec.json"
            gates = root / "gates"
            gates.mkdir()
            (gates / "gate.py").write_text("assert True\n", encoding="utf-8")
            log = root / "flight_recorder.jsonl"
            spec.write_text('{"v": 1}\n', encoding="utf-8")
            _run_cli(["freeze-spec", "--spec", str(spec), "--gates", str(gates), "--log", str(log)])

            rc, ref = _run_cli([
                "refusal",
                "--log", str(log),
                "--spec-sha", "deadbeef",
                "--loop", "2",
                "--bound", "thermal",
                "--measured", "95C",
                "--required", "<= 80C",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(ref["meta"]["spec_sha256"], "deadbeef")
            self.assertNotIn("bundle_sha256", ref["meta"])

    def test_freeze_relative_and_verify_absolute_from_other_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as other_cwd:
            root = Path(td)
            spec = root / "spec.json"
            gates = root / "gates"
            gates.mkdir()
            (gates / "check_stress.py").write_text("assert True\n", encoding="utf-8")
            log = root / "flight_recorder.jsonl"
            spec.write_text('{"sf": 2.0}\n', encoding="utf-8")

            prev_cwd = os.getcwd()
            try:
                os.chdir(root)
                rc, rec = _run_cli([
                    "freeze-spec",
                    "--spec", "spec.json",
                    "--gates", "gates/",
                    "--log", "flight_recorder.jsonl",
                ])
                self.assertEqual(rc, 0)
                self.assertIn("gates/check_stress.py", rec["meta"]["gates_sha256"])

                os.chdir(other_cwd)
                vrc, vres = _run_cli([
                    "verify-freeze",
                    "--spec", str(spec),
                    "--gates", str(gates),
                    "--log", str(log),
                ])
                self.assertEqual(vrc, 0)
                self.assertTrue(vres["ok"])
            finally:
                os.chdir(prev_cwd)

    def test_symlinks_in_gates_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside"
            outside.mkdir()
            outside_file = outside / "mutable.py"
            outside_file.write_text("x = 1\n", encoding="utf-8")

            # 1) Symlinked subdirectory inside gates/
            g1 = root / "gates_symdir"
            g1.mkdir()
            (g1 / "real.py").write_text("assert True\n", encoding="utf-8")
            (g1 / "helpers").symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                FR.collect_gate_hashes([g1], base_dir=root)

            # 2) Symlinked file inside gates/
            g2 = root / "gates_symfile"
            g2.mkdir()
            (g2 / "link.py").symlink_to(outside_file)
            with self.assertRaises(ValueError):
                FR.collect_gate_hashes([g2], base_dir=root)

            # 3) Broken symlink inside gates/
            g3 = root / "gates_broken"
            g3.mkdir()
            (g3 / "real.py").write_text("assert True\n", encoding="utf-8")
            (g3 / "broken.py").symlink_to(root / "does_not_exist.py")
            with self.assertRaises(ValueError):
                FR.collect_gate_hashes([g3], base_dir=root)

            # 4) Top-level symlink passed directly to --gates
            top_link = root / "top_gate.py"
            top_link.symlink_to(outside_file)
            with self.assertRaises(ValueError):
                FR.collect_gate_hashes([top_link], base_dir=root)

    def test_verify_freeze_malformed_gates_without_bundle_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = root / "spec.json"
            log = root / "flight_recorder.jsonl"
            spec.write_text('{"v": 1}\n', encoding="utf-8")
            FR.append_event(
                log,
                event="SPEC_FREEZE",
                actor="owner",
                phase="governance",
                meta={
                    "spec_path": str(spec),
                    "sha256": FR.sha256_file(spec),
                    "gates_sha256": {"gates/a.py": "abc"},
                },
            )
            vrc, vres = _run_cli(["verify-freeze", "--spec", str(spec), "--log", str(log)])
            self.assertEqual(vrc, 1)
            self.assertEqual(vres["error"], "malformed_freeze_missing_bundle_sha256")

    def test_refusal_rejects_blank_fields_and_directory_out_without_writing_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log = root / "flight_recorder.jsonl"
            out_dir = root / "existing_dir"
            out_dir.mkdir()
            with self.assertRaises(ValueError):
                FR.main([
                    "refusal",
                    "--log", str(log),
                    "--spec-sha", "abc123",
                    "--loop", "1",
                    "--bound", "   ",
                    "--measured", "1",
                    "--required", "2",
                ])
            with self.assertRaises(ValueError):
                FR.main([
                    "refusal",
                    "--log", str(log),
                    "--spec-sha", "abc123",
                    "--loop", "1",
                    "--bound", "stress",
                    "--measured", "1",
                    "--required", "2",
                    "--out", str(out_dir),
                ])
            self.assertFalse(log.exists())


if __name__ == "__main__":
    unittest.main()
