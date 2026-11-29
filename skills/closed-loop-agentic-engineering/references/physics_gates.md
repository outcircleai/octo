# Physics, CAD & Blind-Review Gates

Use these deterministic Python gates to prevent silent modeling errors, fake convergence, and solver artifacts.

## 1. Associative CAD Gate (FreeCAD)

Every `.FCStd` deliverable must pass all three checks in headless FreeCAD (`freecadcmd`):

- **Zero Degrees of Freedom:** For every `Sketcher::SketchObject`, assert `sketch.solve() == 0` and `len(sketch.MissingCoincidences) == 0` and `DOF == 0`.
- **Live-Recompute Mutation Test:** Perturb at least one driving dimensional parameter (e.g., `+0.5 mm`), call `doc.recompute()`, verify `obj.State == ["Touched"]` clears to `[]` with zero `Error` / `Invalid` shapes, verify bounding box / volume actually changed, then restore the original value.
- **B-Rep Interference Check:** For every pair of distinct solid bodies in the assembly, compute `body_a.Shape.common(body_b.Shape).Volume` and assert `volume_mm3 <= 1e-3` (`0.00 mm³`).

## 2. Zero-Tensile-Glue Contact Gate (CalculiX)

In CalculiX (`ccx`), default exponential pressure-overclosure settings can accidentally transmit artificial tensile stress ("tensile glue") across unbonded mating faces, hiding bolt lift-off or gasket separation.

### Required `.inp` Contact Card
```calculix
*SURFACE BEHAVIOR, PRESSURE-OVERCLOSURE=EXPONENTIAL
1e-4, 1e-4
```
(`c0 = 1e-4 mm`, `p0 / sigma_inf = 1e-4 MPa` — adjust units consistently if solving in SI `m`/`Pa`.)

### Hard Python `.dat` Assertion
Parse `*CONTACT PRINT` (`CSTR`) blocks from the raw `.dat` file:
```python
assert min_tensile_cstr_mpa >= -0.02, (
    f"Tensile glue detected: min normal contact stress = {min_tensile_cstr_mpa:.4f} MPa (< -0.02 MPa)"
)
```
Any violation is an automatic **P0 Blocker** — do not proceed to release or visualization.

## 3. Conservative Thermal Boundary Conditions (VDI Wärmeatlas G1)

When modeling internal liquid cooling channels without full 3D conjugate CFD:
- Compute Reynolds number `Re`, Prandtl number `Pr`, and Nusselt number `Nu` using **VDI Wärmeatlas G1** (Gnielinski for turbulent/transitional flow, laminar developing flow correlations for `Re < 2300`).
- Apply conservative safety factors for fouling / entrance maldistribution and verify energy balance:
  `Q_total = m_dot * c_p * (T_out - T_in)` must match the integrated heat flux within `<= 2 %`.

## 4. ASME V&V 20 3-Stage Mesh Convergence

Run at least three successively refined 3D quadratic tetrahedral meshes (`C3D10` in Gmsh/CalculiX):

| Stage | Target Growth | Tracked Metrics |
|---|---|---|
| Coarse | Baseline | `T_max`, `σ_vM,p99`, `σ_vM,max`, `Δp` |
| Medium | `>= 2.0x` nodes vs Coarse | `ΔT_max`, `Δσ_p99` |
| Fine | `>= 2.0x` nodes vs Medium | `ΔT_max <= 1.0 %`, `Δσ_p99 <= 5.0 %` |

- Always report **p99 von Mises stress** alongside peak nodal stress (`σ_max`) so local geometric singularities are transparently disclosed rather than masked or misinterpreted.

## 5. Pattern #12 Read-Only Blind-Review Gate

The independent reviewer runs with **read-only tools** and **no access to the builder's chain of thought**:
- Cross-checks every reported metric against raw `.dat`, `.json`, and `.jsonl` ground truth.
- Verifies SHA-256 of `spec.json` matches the latest `SPEC_FREEZE` event in `flight_recorder.jsonl`.
- Flags any silently relaxed constraint as **P0**.
- **Pass Threshold:** `score >= 85 / 100` AND `P0 == 0` → `APPROVED_GREEN`.
