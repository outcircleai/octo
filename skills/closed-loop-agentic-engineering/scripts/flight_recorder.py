#!/usr/bin/env python3
"""Append-only Flight Recorder for Closed-Loop Agentic Engineering.

Supports:
  - SHA-256 cryptographic spec freeze (`freeze-spec`)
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
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Closed-Loop Engineering Flight Recorder")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_freeze = sub.add_parser("freeze-spec", help="Hash spec file (SHA-256) and log SPEC_FREEZE")
    p_freeze.add_argument("--spec", required=True, type=Path)
    p_freeze.add_argument("--log", required=True, type=Path)
    p_freeze.add_argument("--version", default="v1")
    p_freeze.add_argument("--actor", default="owner")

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
        digest = sha256_file(args.spec)
        rec = append_event(
            args.log,
            event="SPEC_FREEZE",
            actor=args.actor,
            phase="governance",
            meta={"spec_path": str(args.spec), "sha256": digest, "version": args.version},
        )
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
