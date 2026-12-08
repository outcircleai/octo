---
name: closed-loop-agentic-engineering
description: End-to-end Closed-Loop Agentic Engineering workflow for real CAD, coupled FEM/multiphysics simulation, SHA-256 spec-freeze governance, honest Flight Recorder telemetry, and Pattern #12 Read-Only Blind-Review (>= 85/100, 0 P0). Use for hardware, mechanical, thermal, structural, or simulation engineering projects using FreeCAD, Gmsh, CalculiX, and Blender.
---

# Closed-Loop Agentic Engineering

Battle-tested methodology for autonomous yet auditable engineering projects — going far beyond "prompt-to-CAD". Every geometry, mesh, solver result, and spec change is cryptographically anchored, physically gated, and independently verified by a read-only Blind-Reviewer before release.

## Hard Non-Negotiable Rules

1. **SHA-256 Spec-Freeze Before First Sketch**
   - Write frozen requirements (`spec.json`) before creating any CAD geometry and compute its SHA-256 hash.
   - Record a `SPEC_FREEZE` event in the append-only Flight Recorder.
   - **Never silently relax a requirement.** If physics hits a hard wall, stop, emit a machine-checkable `HARD_REFUSAL` record (`scripts/flight_recorder.py refusal ...` with `spec_sha256`, failing `bound`, `measured` vs. `required`, `loop` count, and raw solver artifact hashes), document the trade-off, and require an explicit owner decision (`HUMAN_DECISION` + new `SPEC_FREEZE` Engineering Change Request / ECR).

2. **Real Associative CAD Only (FreeCAD `PartDesign::Body`)**
   - Every sketch must be fully constrained (`DOF = 0`).
   - Run a **live-recompute mutation test** (perturb a driving parameter, recompute, assert geometry updates cleanly without topological breakage, restore).
   - Run a **B-Rep collision / interference check** asserting `0.00 mm³` unintended overlap.
   - **Mid-Loop Meshing / Dirty-Topology Recovery:** Mutate CAD parameters only inside explicit geometric bounds, checkpoint the last valid CAD/mesh state, and on a Gmsh/B-Rep dirty-topology failure roll back to the last valid geometry instead of tweaking blindly; cap consecutive meshing failures (e.g. `<= 2` retries) and emit a `HARD_REFUSAL` if topology stays broken.

3. **Zero-Tensile-Glue Contact Gate (CalculiX `*CONTACT PAIR`)**
   - Coupled thermal/structural assemblies must never rely on accidental tensile adhesion across unbonded interfaces.
   - Enforce `sigma_inf = 1e-4 MPa`, `c0 = 1e-4 mm` (or stricter) on `*SURFACE BEHAVIOR, PRESSURE-OVERCLOSURE=EXPONENTIAL`.
   - Run a hard Python gate parsing raw `.dat` contact stress (`CSTR`):
     `assert min_tensile_cstr_mpa >= -0.02` (MPa). See `references/physics_gates.md`.

4. **ASME V&V 20 3-Stage Mesh Convergence**
   - Run **Coarse → Medium → Fine** with `>= 2.0x` node growth per stage (e.g. C3D10 tetrahedral elements in Gmsh + CalculiX).
   - Report both `ΔT_max` and `Δσ_p99` across refinement stages.
   - Disclose local stress singularities (re-entrant corners, bolt head edges) transparently instead of hiding them.
   - **No Unconverged Delta Claims:** If `convergence_pass == false` on any loop, forbid reporting loop-to-loop `%` stress/thermal reductions as verified design gains in summaries, demos, or posts.

5. **Independent Read-Only Blind-Review (Pattern #12)**
   - Launch a **separate read-only reviewer agent** with zero builder chat history.
   - Hand it only raw artifacts: frozen `spec.json`, `.dat`/JSON solver outputs, Python gate logs, rendered screenshots, and the Flight Recorder JSONL.
   - **Release Gate:** `score >= 85 / 100` AND `0 P0 blockers` (`APPROVED_GREEN`). Any P0 forces a closed-loop fix and a fresh Blind-Review pass.

6. **Honest Flight Recorder Accounting**
   - Log every tool invocation, solver run, LLM turn, and human decision via `scripts/flight_recorder.py`.
   - Compute **net active time via interval union** so overlapping wrappers never double-count and idle wall-clock gaps are excluded. See `references/flight_recorder.md`.

7. **v2 Anti-Gaming Verifier Rules (Hardened Closed-Loop Standard)**
   - **Hash Spec + Test Suite Together & Isolate Writes:** Treat `gates/*.py` as a *second spec*. Compute SHA-256 hashes over both `spec.json` and the deterministic test suite via `scripts/flight_recorder.py freeze-spec --spec spec.json --gates gates/ --log flight_recorder.jsonl` (re-check with `verify-freeze`), and run the worker with **read-only** access (or a separate verifier sandbox/user) so it cannot weaken or regenerate checks.
   - **Known-Bad Fixture Proof:** Before accepting any `PASS`, prove the test suite can fail by running an automated `pytest` negative-test suite against synthetic known-bad fixtures (e.g., tampered SHA-256, under-sized wall, non-convergent mesh) — relying only on real failed runs is not sufficient.
   - **Visible Suite vs. Rotated Hidden Holdout ("Spent" Rule):** Use the visible test suite for worker iteration/learning and a separate **hidden holdout** purely for measurement (returning only coarse property-level failure signals). The moment a hidden check directly shapes a fix, treat it as **spent** — promote it into the visible suite and rotate a fresh check into the holdout.
   - **Ratchet + Fresh Perturbation (No Knife-Edge Passes):** Every shortcut caught by the blind reviewer becomes permanent deterministic check `N+1`. To prevent knife-edge optimization (e.g., `+0.012 °C` margin), re-test the final candidate under fresh per-run **perturbations** (slightly worse ambient/boundary tolerances) rather than only a static safety band.
   - **Self-Contained Refusal Records (Auditable Hard Stops):** Whenever the loop aborts as unsolvable inside the frozen spec, attach a standalone `HARD_REFUSAL` record (`scripts/flight_recorder.py refusal --log flight_recorder.jsonl --loop <n> --bound <name> --measured <val> --required <threshold> --artifact <raw_solver_output> --out refusal_record.json`) carrying the spec hash, unmet bound, loop count, and hashed solver artifacts so the refusal can be re-checked independently later.
   - **Non-Physics / Business Output Checks:** For fuzzier text/business/ad tasks, keep deterministic scripts strictly on mechanically verifiable **output facts** (required fields, source-traceable numbers/dates, pixel/safe-zone geometry, zero invented names/citations) and leave judgment calls to the read-only blind reviewer.

## Recommended Project Layout

```text
<project_dir>/
├── spec.json                    # Frozen requirements (SHA-256 hashed)
├── flight_recorder.jsonl        # Append-only telemetry & ECR audit trail
├── cad/                         # Associative FreeCAD (.FCStd) + exported .step/.stl
├── fem/                         # Gmsh (.geo/.msh) + CalculiX (.inp/.dat/.frd/.ply)
├── gates/                       # Deterministic Python physics & CAD assertions
└── review/                      # Read-only Blind-Review reports & renders
```

## Standard Execution Loop

1. **Check / Install OSS Stack:** Run `scripts/install_oss_stack.sh --check` (or install FreeCAD, Gmsh, CalculiX `ccx`, Blender, and Python scientific deps with 0 EUR license cost).
2. **Freeze Spec + Gates:** Create `spec.json` and `gates/`, then log `SPEC_FREEZE` with `scripts/flight_recorder.py freeze-spec --spec spec.json --gates gates/ --log flight_recorder.jsonl` (verify integrity before accepting any pass via `verify-freeze`).
3. **Parametric CAD + Mutation Gate:** Build associative `PartDesign::Body`, assert `DOF = 0`, mutation recompute, and `0.00 mm³` interference.
4. **Multiphysics FEM + Contact Gate:** Mesh with Gmsh, solve with CalculiX (`*HEAT TRANSFER` → `*STATIC` with `*CONTACT PAIR`), and assert zero-tensile-glue + conservative HTC (VDI Wärmeatlas G1).
5. **3-Stage Convergence (ASME V&V 20):** Run Coarse → Medium → Fine and log `ΔT_max` / `Δσ_p99`.
6. **Blind-Review (Pattern #12):** Run read-only review against ground truth. If physics hits a real spec wall, pause for an explicit `HUMAN_DECISION` ECR (`scripts/flight_recorder.py human-decision ...`).
7. **Publish / Showcase:** Once `>= 85/100` & `0 P0`, optionally pair with the `3d-webgl-showcase` skill to build a `< 1 MB` interactive 3D HTML infographic.
   - **Mandatory Social/Review Video Standard (No Silent Preview Stubs):** Never hand a short silent website hover-loop (e.g., 20s muted preview) to the review board or social posts. Always render a **punchy ~60–90 s H.264/AAC MP4** (`yuv420p`, `+faststart`) directly from the live 3D showcase showing **all core 3D models/failure states** plus the **complete synchronized TTS narration + SFX/score** (dropping bloated marketing outros when a tighter cut tells the full story).

## Bundled References & Scripts

- `references/physics_gates.md` — Contact stress assertions, VDI G1 HTC formulas, ASME V&V 20 criteria, and Blind-Review checklist.
- `references/flight_recorder.md` — Append-only JSONL schema, interval-union math, and ECR governance rules.
- `scripts/install_oss_stack.sh` — Check or install FreeCAD, Gmsh, CalculiX, Blender, and headless Chrome on Linux.
- `scripts/flight_recorder.py` — CLI + library for append-only logging, SHA-256 spec freezing, ECR recording, and net-active-time summarization.
