#!/usr/bin/env python3
"""Append-only Flight Recorder for Closed-Loop Agentic Engineering.

Supports:
  - SHA-256 cryptographic spec + test-suite freeze (`freeze-spec`, `verify-freeze`)
  - Structured, independently verifiable hard-stop refusal records (`refusal`)
  - Explicit ECR / owner decision logging (`human-decision`)
  - Generic tool/LLM/gate/review event logging (`log`)
  - Honest interval-union net-active runtime & cost summary (`summary`)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(ts: str) -> datetime:
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _canonical_gate_key(file_path: Path, base_dir: Path | None) -> str:
    resolved = file_path.resolve()
    if base_dir is not None:
        resolved_base = base_dir.resolve()
        if resolved.is_relative_to(resolved_base):
            return resolved.relative_to(resolved_base).as_posix()
    return resolved.as_posix()


def collect_gate_hashes(
    gate_paths: list[Path],
    base_dir: Path | None = None,
) -> dict[str, str]:
    """Deterministically collect SHA-256 hashes for gate files/directories (fail-closed)."""
    hashes: dict[str, str] = {}
    for raw in gate_paths:
        p = Path(raw)
        if p.is_symlink():
            raise ValueError(f"Symlink gate path is not allowed: {p}")
        if not p.exists():
            raise FileNotFoundError(f"Gate path not found: {p}")
        if p.is_file():
            key = _canonical_gate_key(p, base_dir)
            hashes[key] = sha256_file(p)
        elif p.is_dir():
            resolved_dir = p.resolve()
            files: list[Path] = []
            for entry in sorted(p.rglob("*")):
                if entry.is_symlink():
                    raise ValueError(f"Symlink inside gate directory is not allowed: {entry}")
                rel_parts = entry.relative_to(p).parts
                if "__pycache__" in rel_parts or entry.suffix == ".pyc":
                    continue
                if entry.is_file():
                    if not entry.resolve().is_relative_to(resolved_dir):
                        raise ValueError(f"Gate file escapes gate directory: {entry}")
                    files.append(entry)
            if not files:
                raise ValueError(f"Gate directory contains no verifiable files: {p}")
            for f in files:
                key = _canonical_gate_key(f, base_dir)
                hashes[key] = sha256_file(f)
        else:
            raise ValueError(f"Unsupported gate path type: {p}")
    return dict(sorted(hashes.items()))


def compute_bundle_sha256(spec_sha256: str, gates_sha256: dict[str, str]) -> str:
    payload = json.dumps(
        {"spec_sha256": spec_sha256, "gates_sha256": dict(sorted(gates_sha256.items()))},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def find_latest_event(log_path: Path, event_name: str) -> dict[str, Any] | None:
    if not log_path.exists():
        return None
    latest: dict[str, Any] | None = None
    for line in log_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        if rec.get("event") == event_name:
            latest = rec
    return latest


def append_event(
    log_path: Path,
    event: str,
    actor: str,
    phase: str = "",
    ts_start: str | None = None,
    ts_end: str | None = None,
    cost_usd: float = 0.0,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = utc_now_iso()
    record = {
        "ts_start": ts_start or now,
        "ts_end": ts_end or ts_start or now,
        "event": event,
        "actor": actor,
        "phase": phase,
        "cost_usd": round(float(cost_usd), 6),
        "meta": meta or {},
    }
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def interval_union_seconds(intervals: list[tuple[float, float]]) -> float:
    """Compute exact net active seconds via interval union (zero wrapper double-counting)."""
    valid = sorted((a, b) for a, b in intervals if b >= a)
    if not valid:
        return 0.0
    merged_start, merged_end = valid[0]
    total = 0.0
    for start, end in valid[1:]:
        if start <= merged_end:
            if end > merged_end:
                merged_end = end
        else:
            total += merged_end - merged_start
            merged_start, merged_end = start, end
    total += merged_end - merged_start
    return total


def summarize_log(log_path: Path) -> dict[str, Any]:
    if not log_path.exists():
        raise FileNotFoundError(f"Flight recorder log not found: {log_path}")

    events: list[dict[str, Any]] = []
    intervals: list[tuple[float, float]] = []
    total_cost = 0.0
    latest_spec_freeze: dict[str, Any] | None = None
    human_decisions: list[dict[str, Any]] = []
    hard_refusals: list[dict[str, Any]] = []

    for line in log_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        events.append(rec)
        total_cost += float(rec.get("cost_usd") or 0.0)
        ts_s = rec.get("ts_start")
        ts_e = rec.get("ts_end")
        if ts_s and ts_e:
            t0 = parse_iso(ts_s).timestamp()
            t1 = parse_iso(ts_e).timestamp()
            if t1 >= t0:
                intervals.append((t0, t1))
        if rec.get("event") == "SPEC_FREEZE":
            latest_spec_freeze = rec
        elif rec.get("event") == "HUMAN_DECISION":
            human_decisions.append(rec)
        elif rec.get("event") == "HARD_REFUSAL":
            hard_refusals.append(rec)

    net_sec = interval_union_seconds(intervals)
    wall_sec = (max(b for _, b in intervals) - min(a for a, _ in intervals)) if intervals else 0.0
    return {
        "events_count": len(events),
        "net_active_seconds": round(net_sec, 2),
        "net_active_minutes": round(net_sec / 60.0, 2),
        "wall_clock_seconds": round(wall_sec, 2),
        "total_cost_usd": round(total_cost, 4),
        "latest_spec_freeze": latest_spec_freeze,
        "human_decisions_count": len(human_decisions),
        "hard_refusals_count": len(hard_refusals),
        "latest_hard_refusal": hard_refusals[-1] if hard_refusals else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Closed-Loop Engineering Flight Recorder")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_freeze = sub.add_parser("freeze-spec", help="Hash spec (and optional gates) via SHA-256 and log SPEC_FREEZE")
    p_freeze.add_argument("--spec", required=True, type=Path)
    p_freeze.add_argument("--gates", nargs="+", type=Path, default=None, help="Optional gate files or directories to hash alongside spec.json")
    p_freeze.add_argument("--log", required=True, type=Path)
    p_freeze.add_argument("--version", default="v1")
    p_freeze.add_argument("--actor", default="owner")

    p_verify = sub.add_parser("verify-freeze", help="Verify spec (and optional gates) match the latest SPEC_FREEZE hash")
    p_verify.add_argument("--spec", required=True, type=Path)
    p_verify.add_argument("--gates", nargs="+", type=Path, default=None)
    p_verify.add_argument("--log", required=True, type=Path)

    p_refusal = sub.add_parser("refusal", help="Log a structured, re-checkable HARD_REFUSAL record when a spec bound cannot be met")
    p_refusal.add_argument("--log", required=True, type=Path)
    p_refusal.add_argument("--spec-sha", default=None, help="SHA-256 of frozen spec (defaults to latest SPEC_FREEZE in --log)")
    p_refusal.add_argument("--loop", required=True, type=int, help="Loop count where execution stopped (>= 0)")
    p_refusal.add_argument("--bound", required=True, help="Spec constraint / bound that could not be met")
    p_refusal.add_argument("--measured", required=True, help="Measured solver/verifier value at stop")
    p_refusal.add_argument("--required", required=True, help="Frozen spec threshold required")
    p_refusal.add_argument("--reason", default="", help="Concise physical/engineering explanation")
    p_refusal.add_argument("--artifact", action="append", type=Path, default=[], help="Raw artifact path(s) to hash into the refusal record")
    p_refusal.add_argument("--out", type=Path, default=None, help="Optional standalone JSON path for the refusal record")
    p_refusal.add_argument("--actor", default="verifier")

    p_ecr = sub.add_parser("human-decision", help="Log an explicit owner ECR / HUMAN_DECISION")
    p_ecr.add_argument("--log", required=True, type=Path)
    p_ecr.add_argument("--ecr-id", required=True)
    p_ecr.add_argument("--decision", required=True)
    p_ecr.add_argument("--rationale", required=True)
    p_ecr.add_argument("--actor", default="owner")

    p_log = sub.add_parser("log", help="Append a generic telemetry event")
    p_log.add_argument("--log", required=True, type=Path)
    p_log.add_argument("--event", required=True)
    p_log.add_argument("--actor", required=True)
    p_log.add_argument("--phase", default="")
    p_log.add_argument("--ts-start", default=None)
    p_log.add_argument("--ts-end", default=None)
    p_log.add_argument("--cost-usd", type=float, default=0.0)
    p_log.add_argument("--meta-json", default="{}")

    p_sum = sub.add_parser("summary", help="Print interval-union net-active time & cost JSON")
    p_sum.add_argument("--log", required=True, type=Path)

    args = parser.parse_args(argv)

    if args.cmd == "freeze-spec":
        if args.spec.is_symlink():
            raise ValueError(f"Symlink spec path is not allowed: {args.spec}")
        digest = sha256_file(args.spec)
        base_dir = args.spec.resolve().parent
        meta: dict[str, Any] = {"spec_path": str(args.spec), "sha256": digest, "version": args.version}
        if args.gates:
            gates_hashes = collect_gate_hashes(args.gates, base_dir=base_dir)
            meta["gates_sha256"] = gates_hashes
            meta["bundle_sha256"] = compute_bundle_sha256(digest, gates_hashes)
        rec = append_event(
            args.log,
            event="SPEC_FREEZE",
            actor=args.actor,
            phase="governance",
            meta=meta,
        )
        print(json.dumps(rec, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "verify-freeze":
        freeze = find_latest_event(args.log, "SPEC_FREEZE")
        if not freeze:
            print(json.dumps({"ok": False, "error": "no SPEC_FREEZE event found in log"}, indent=2))
            return 1
        fmeta = freeze.get("meta") or {}
        try:
            if args.spec.is_symlink():
                raise ValueError(f"Symlink spec path is not allowed: {args.spec}")
            actual_spec = sha256_file(args.spec)
        except (FileNotFoundError, ValueError, OSError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            return 1
        expected_spec = fmeta.get("sha256")
        if actual_spec != expected_spec:
            print(json.dumps({"ok": False, "error": "spec_sha256_mismatch", "expected": expected_spec, "actual": actual_spec}, indent=2))
            return 1
        expected_bundle = fmeta.get("bundle_sha256")
        has_gates_meta = bool(expected_bundle) or bool(fmeta.get("gates_sha256"))
        if has_gates_meta:
            if not expected_bundle:
                print(json.dumps({"ok": False, "error": "malformed_freeze_missing_bundle_sha256"}, indent=2))
                return 1
            if not args.gates:
                print(json.dumps({"ok": False, "error": "gates_required_for_bundle_verification"}, indent=2))
                return 1
            try:
                base_dir = args.spec.resolve().parent
                actual_gates = collect_gate_hashes(args.gates, base_dir=base_dir)
            except (FileNotFoundError, ValueError, OSError) as exc:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
                return 1
            actual_bundle = compute_bundle_sha256(actual_spec, actual_gates)
            if actual_bundle != expected_bundle:
                print(json.dumps({
                    "ok": False,
                    "error": "bundle_sha256_mismatch",
                    "expected_bundle": expected_bundle,
                    "actual_bundle": actual_bundle,
                    "expected_gates": fmeta.get("gates_sha256"),
                    "actual_gates": actual_gates,
                }, indent=2))
                return 1
        elif args.gates:
            print(json.dumps({"ok": False, "error": "freeze_has_no_gates_bundle"}, indent=2))
            return 1
        print(json.dumps({"ok": True, "spec_sha256": actual_spec, "bundle_sha256": expected_bundle}, indent=2))
        return 0

    if args.cmd == "refusal":
        if args.loop < 0:
            raise ValueError("--loop must be >= 0")
        for field_name, val in (("--bound", args.bound), ("--measured", args.measured), ("--required", args.required)):
            if not str(val or "").strip():
                raise ValueError(f"{field_name} must be non-empty")
        if args.out and args.out.exists() and args.out.is_dir():
            raise ValueError(f"--out path is a directory: {args.out}")
        freeze = find_latest_event(args.log, "SPEC_FREEZE")
        fmeta = (freeze.get("meta") or {}) if freeze else {}
        spec_sha = (args.spec_sha or "").strip() or str(fmeta.get("sha256") or "").strip()
        if not spec_sha:
            raise ValueError("Cannot log HARD_REFUSAL without --spec-sha or a prior SPEC_FREEZE in --log")
        artifacts: list[dict[str, str]] = []
        for art in args.artifact:
            if not art.is_file():
                raise FileNotFoundError(f"Refusal artifact not found: {art}")
            artifacts.append({"path": str(art), "sha256": sha256_file(art)})
        meta = {
            "spec_sha256": spec_sha,
            "loop": args.loop,
            "bound": args.bound.strip(),
            "measured": args.measured.strip(),
            "required": args.required.strip(),
        }
        if fmeta.get("bundle_sha256") and spec_sha == fmeta.get("sha256"):
            meta["bundle_sha256"] = fmeta["bundle_sha256"]
        if args.reason:
            meta["reason"] = args.reason
        if artifacts:
            meta["artifacts"] = artifacts
        rec = append_event(
            args.log,
            event="HARD_REFUSAL",
            actor=args.actor,
            phase="governance",
            meta=meta,
        )
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(rec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps(rec, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "human-decision":
        rec = append_event(
            args.log,
            event="HUMAN_DECISION",
            actor=args.actor,
            phase="governance",
            meta={"ecr_id": args.ecr_id, "decision": args.decision, "rationale": args.rationale},
        )
        print(json.dumps(rec, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "log":
        meta = json.loads(args.meta_json)
        rec = append_event(
            args.log,
            event=args.event,
            actor=args.actor,
            phase=args.phase,
            ts_start=args.ts_start,
            ts_end=args.ts_end,
            cost_usd=args.cost_usd,
            meta=meta,
        )
        print(json.dumps(rec, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "summary":
        print(json.dumps(summarize_log(args.log), indent=2, ensure_ascii=False))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
