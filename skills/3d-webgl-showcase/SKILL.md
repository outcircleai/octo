---
name: 3d-webgl-showcase
description: Build a standalone (< 1 MB) interactive Three.js 3D WebGL Infographic ("The Last Boring Slide" Swiss-Minimal style) embedding real quantized CAD/FEM meshes (.stl/.ply), live 3D->2D leader-line callouts, typewriter storytelling, optional Engineering X-Ray Drawer, Web Audio API, and Pattern #12 headless Chrome visual Blind-Review (>= 90/100, 0 P0).
---

# 3D WebGL Showcase ("The Last Boring Slide")

Turn real engineering, product, or simulation deliverables into a single, self-contained `< 1 MB` interactive HTML 3D story — zero build server, zero fake renders, 100 % verified against ground truth via headless Chrome screenshots and Pattern #12 Blind-Review.

## Hard Non-Negotiable Rules

1. **Single-File Standalone HTML (`< 1 MB`)**
   - Pack real binary `.stl` and ASCII `.ply` (with vertex RGB colors) meshes using `scripts/pack_meshes_template.py`:
     - Quantize vertex coordinates to `Int16` (`0.01 mm` precision) + `Uint8` RGB colors.
     - Compress with `gzip` (`level=9`) + `base64`.
     - Decode natively in the browser via `DecompressionStream("gzip")` directly into `THREE.BufferGeometry`.
   - Total output must stay `< 1 MB` and run offline/standalone.

2. **Swiss-Minimal Aesthetic (`#F6F5F1`)**
   - Warm gallery off-white background (`#F6F5F1`), crisp ink (`#141619`), subtle architectural hairlines, and **one restrained accent color (`#E04F26`)**.
   - Use `Z_STEP >= 55` units between story stops **plus active-stop visibility toggling** so distant stops never photobomb the background corridor.
   - `ACESFilmicToneMapping`, smooth damped camera interpolation, mouse drag, scroll, and keyboard controls (`← →`, `Space`, `M`, `D`).

3. **Chronological Honesty (Zero Spoilers)**
   - **Stop 0** introduces the real-world problem with a neutral closed envelope — never spoil the finished geometry at `t = 0:00`.
   - **Stop 1** shows only the unmilled design-space blank + frozen `design_bounds` — never present final solved dimensions as initial inputs.
   - **Iteration Stops** compare exact historical versions (e.g., rejected pre-ECR build vs. approved post-ECR build), never recycled placeholders.

4. **Self-Explanatory UX & X-Ray Drawer**
   - **Live `3D → 2D` SVG Leader-Line Callouts:** Project exact `THREE.Object3D` child anchors via `vec3.project(camera)` on every frame, clamping cleanly whenever the right-hand drawer opens.
   - **FEM Colorbar Legends + Exact 3D Hotspot Coordinates:** Every thermal/stress mesh must show its true scale and ground-truth peak coordinates.
   - **Typewriter Copy + Explicit Role Badges:** Label each stop clearly (e.g., `AUFTRAG`, `KI-PRÜFER`, `MENSCH`, `KI-BUILDER`, `FREIGEGEBEN`).
   - **Optional Engineering X-Ray Drawer (`D`):** Collapsed by default; when opened, shifts metrics cleanly (zero overlap), pauses auto-play, and keeps wheel-scrolling inside the drawer.
   - **Procedural Web Audio API:** Synthesized ambient pad + cue tones unlocked cleanly only after clicking a **Start** gate button.

5. **Closed-Loop Visual Blind-Review (`>= 90/100` & `0 P0`)**
   - Always implement deterministic URL hash hooks: `#stop=0..N` (bypasses Start gate directly to stop `N`) and `#stop=N&details=1` (opens the X-Ray Drawer).
   - Capture every stop (`1600×900` PNGs) via `scripts/audit_webgl_stops.py`.
   - Run an independent **read-only Blind-Review (Pattern #12)** comparing generator code, rendered screenshots, and raw ground-truth JSONs against `references/blind_review_rubric.md`.
   - Fix all P0 and P1 findings and re-audit until **`APPROVED_GREEN` (`>= 90/100`, `0 P0`)**.

## Standard Workflow

1. **Freeze Storyline & Ground Truth:** Map each stop (`0..N`) to exact JSON metrics, mesh versions, and role badges.
2. **Pack Meshes & Generate HTML:** Use `scripts/pack_meshes_template.py` to quantize `.stl`/`.ply` meshes and emit the standalone HTML with `#stop=N` and `&details=1` hooks.
3. **Render Headless Audit PNGs:**
   ```bash
   python3 scripts/audit_webgl_stops.py --html path/to/showcase.html --stops 8 --drawer-stop 5 --out-dir audit_pngs/
   ```
4. **Run Pattern #12 Blind-Review:** Pass generator script + `audit_pngs/*.png` + raw ground-truth JSONs to a read-only reviewer using `references/blind_review_rubric.md`.
5. **Close the Loop:** Resolve every P0/P1 issue, regenerate HTML + PNGs, and re-verify until `>= 90/100` & `0 P0`.

## Bundled Scripts & References

- `scripts/pack_meshes_template.py` — Binary `.stl` and ASCII `.ply` (RGB) Int16+gzip+base64 packer + browser `DecompressionStream("gzip")` decoder snippet.
- `scripts/audit_webgl_stops.py` — Headless Chrome/Chromium WebGL screenshot harness for `#stop=0..N` and `#stop=K&details=1`.
- `references/blind_review_rubric.md` — Scoring rubric and P0/P1 checklist for `>= 90/100` & `0 P0` release approval.
