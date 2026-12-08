# Honest Flight Recorder & ECR Governance

Engineering claims about AI-assisted speed and cost are only credible if every step is logged in an append-only ledger and summarized without double-counting.

## Event Schema (`flight_recorder.jsonl`)

Each line is a self-contained JSON object:

```json
{
  "ts_start": "2026-11-29T10:00:00Z",
  "ts_end": "2026-11-29T10:01:42Z",
  "event": "SOLVER_RUN",
  "actor": "ccx",
  "phase": "fem_fine",
  "cost_usd": 0.0,
  "meta": {"nodes": 58953, "rc": 0}
}
```

### Mandatory Governance Events

| Event | Purpose | Required `meta` Fields |
|---|---|---|
| `SPEC_FREEZE` | Cryptographic lock of `spec.json` (and optional `gates/`) before CAD/FEM | `spec_path`, `sha256`, `version` (+ optional `gates_sha256`, `bundle_sha256`) |
| `HARD_REFUSAL` | Self-contained, re-checkable hard stop when a spec bound cannot be met | `spec_sha256`, `loop`, `bound`, `measured`, `required` (+ optional `bundle_sha256`, `reason`, `artifacts`) |
| `HUMAN_DECISION` | Explicit owner approval for any spec relaxation / ECR | `ecr_id`, `decision`, `rationale` |
| `GATE_RESULT` | Pass/fail record of CAD, contact, or convergence gates | `gate`, `passed`, `metrics` |
| `BLIND_REVIEW` | Pattern #12 independent review verdict | `score`, `p0_count`, `verdict` |

## Interval-Union Net Active Time

Wall-clock duration (`last_ts_end - first_ts_start`) inflates runtime with overnight pauses or human waiting time. Conversely, summing individual step durations double-counts nested wrapper scripts (e.g., an orchestrator calling `gmsh` and `ccx`).

**Rule:** Compute **net active runtime** by merging all `[ts_start, ts_end]` intervals (`interval union`):
1. Parse every event with valid `ts_start <= ts_end`.
2. Sort intervals by `ts_start`.
3. Merge overlapping intervals `[a, b]` and `[c, d]` when `c <= b` into `[a, max(b, d)]`.
4. Sum merged durations → exact net active seconds (0 idle inflation, 0 wrapper double-counting).

## Cost Transparency

- Log `cost_usd` per LLM turn or cloud compute step.
- If any phase has unlogged or estimated cost (e.g., interactive debugging), disclose the exact scope explicitly in the summary footer — never silently omit it.
