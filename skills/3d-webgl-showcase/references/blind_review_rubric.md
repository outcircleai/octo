# Pattern #12 Blind-Review Rubric — 3D WebGL Showcase

**Release Gate:** `score >= 90 / 100` AND `0 P0 blockers` (`APPROVED_GREEN`).

The reviewer must be an **independent read-only agent** with zero builder conversation history. Provide only:
1. The HTML generator script,
2. All headless WebGL screenshots (`stop_0..N.png` + `stop_K_drawer.png`),
3. Unmodified ground-truth JSONs (frozen `spec.json`, simulation summaries, `flight_recorder.jsonl`).

## Automatic P0 Blockers (Any single P0 = REJECT)

- **Chronology Spoiler at `t = 0:00`:** Final solved geometry or post-ECR dimensions appear in Stop 0 or Stop 1 instead of a neutral envelope / unmilled design-space blank.
- **Wrong Comparison Version:** Before/after ECR comparison uses a mismatched mesh or stale numbers.
- **Ground-Truth Mismatch:** Any displayed temperature, pressure, stress, dimension, runtime, cost, standard, or 3D hotspot coordinate deviates from raw ground-truth JSONs without explicit disclosure.
- **3D Geometry Defect:** Colliding covers/fins, fluid particles clipping through solid walls, or background Z-corridor photobombing from adjacent stops.
- **UX Overlap / Broken Controls:** Open X-Ray Drawer covers metrics or leader-line callouts, wheel scrolling hijacks stop navigation while reading the drawer, or auto-play advances while the drawer is open.

## Scoring Breakdown (100 Points Total)

| Category | Max | What to Verify |
|---|---|---|
| **1. Ground-Truth & Scientific Fidelity** | 30 | 1:1 match of every number, unit, standard, FEM colorbar scale, hotspot coordinate, and Flight Recorder cost/time disclosure |
| **2. Chronological Honesty & Story Clarity** | 20 | Clear role badges, zero t=0 spoilers, real engineering tension + explicit human ECR decision |
| **3. 3D Visual Quality & Swiss-Minimal Craft** | 25 | `#F6F5F1` gallery clarity, crisp `#E04F26` accent restraint, zero photobombing, readable `3D→2D` leader lines |
| **4. UX & Engineering X-Ray Drawer** | 15 | Clean drawer toggle (`D`), metric shift, callout clamping, drawer-safe scroll, Web Audio Start gate |
| **5. Standalone Delivery & Auditability** | 10 | Single-file HTML `< 1 MB`, offline-safe, deterministic `#stop=N` & `&details=1` hooks working |

## Verdict Format

```text
VERDICT: APPROVED_GREEN | REJECT_FIX_REQUIRED
SCORE: XX / 100
P0 BLOCKERS: N
P1 FINDINGS: N
P2 POLISH: N
```

If `REJECT_FIX_REQUIRED`, list every P0/P1 with exact stop number, screenshot evidence, and ground-truth reference, fix all P0/P1 items in the generator, re-render all PNGs, and run Blind-Review #2.
