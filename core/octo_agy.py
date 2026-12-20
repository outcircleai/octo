#!/usr/bin/env python3
"""octo_agy.py: Shared least-privilege `agy` CLI subprocess runner for Chat, Triage & Self-Heal.

Layer 1 adapter (depends only on Layer 0 `octo_store`):
- Single streaming JSON event parser and watchdog (timeout / cancel / E-STOP / heartbeat)
- Process-group cleanup (`os.killpg`) and bounded stderr draining
- Exposes `build_agy_runner` (Chat/Triage), `build_agy_heal_runner` (Self-Heal) & `default_cli_runner`
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from octo_store import is_safe_doc_id

CORE_DIR = pathlib.Path(__file__).resolve().parent
RUNNER_TIMEOUT_S = 90
AGENT_TIMEOUT_S = 0
AGENT_IDLE_TIMEOUT_S = 0
WATCHDOG_INTERVAL_S = 2.0
LIVE_POLL_INTERVAL_S = 4.0
MAX_STDERR_BYTES = 16384
DEFAULT_BRAIN_DIR = "~/.gemini/antigravity-cli/brain"
_SUBAGENT_ID_RE = re.compile(r'"conversationId"\s*:\s*"([A-Za-z0-9._-]+)"')
_TASK_ID_RE = re.compile(r'Task id[:\s]+"?([A-Za-z0-9._-]+/task-[0-9]+)"?')
_SENDER_RE = re.compile(r"sender=([A-Za-z0-9._/-]+)")

DEFAULT_MODELS = [
    {"id": "gemini-4-neon", "label": "Gemini 4 Neon (Default)", "default_effort": "medium"},
    {"id": "claude-opus-5-5", "label": "Claude Opus 5.5", "default_effort": "high"},
    {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen", "default_effort": "medium"},
    {"id": "gemini-4-carbon", "label": "⚡ Gemini 4 Carbon", "default_effort": "low"},
]
DEFAULT_EFFORTS = ["low", "medium", "high", "xhigh"]
VALID_EFFORTS = frozenset(DEFAULT_EFFORTS)
READ_TOOLS = frozenset({"read_file", "view_file", "list_dir", "grep_search", "find_by_name", "search_web"})
EDIT_TOOLS = frozenset({"write_file", "edit_file", "replace_file_content"})
IGNORED_STEP_TYPES = frozenset({"user_input", "system_message", "ephemeral_message", "checkpoint"})


def kill_proc_group(proc: subprocess.Popen[str], lock: threading.Lock | None = None) -> None:
    """Terminate an entire subprocess group safely (SIGTERM then SIGKILL)."""
    def _do() -> None:
        if proc.poll() is not None:
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                return
            except Exception:
                continue
            try:
                proc.wait(timeout=3 if sig == signal.SIGTERM else 1)
                return
            except Exception:
                pass

    if lock is not None:
        with lock:
            _do()
    else:
        _do()


def resolve_agy_model(
    model: str,
    effort: str,
    *,
    allowed_models: set[str] | None = None,
) -> tuple[str, str]:
    raw_m = str(model or "").strip()
    if not is_safe_doc_id(raw_m) or (allowed_models and raw_m not in allowed_models):
        raw_m = "gemini-4-neon"
    eff = effort if effort in DEFAULT_EFFORTS else "medium"
    if raw_m in ("gemini-4-neon", "gemini-4-hydrogen"):
        return f"{raw_m}-{eff}", eff
    if raw_m in ("claude-opus-5-5", "claude-sonnet-5-5", "gemini-4-carbon"):
        clamped = "high" if eff == "xhigh" else eff
        return f"{raw_m}-{clamped}", clamped
    return raw_m, eff


def default_cli_runner(cmd: list[str], timeout_s: int = RUNNER_TIMEOUT_S) -> Callable[[str], str]:
    """Simple stdin->stdout runner for non-`agy` CLI tools."""
    if not cmd or not isinstance(cmd[0], str):
        raise ValueError("chat runner cmd must be a non-empty argv list")

    def _run(prompt: str) -> str:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(input=prompt, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            kill_proc_group(proc)
            raise RuntimeError(f"chat_runner_timeout_{timeout_s}s")
        finally:
            _close_pipes(proc.stdin, proc.stdout, proc.stderr)
        if proc.returncode != 0:
            raise RuntimeError(f"chat_runner_failed_rc_{proc.returncode}:{(err or out).strip()[:200]}")
        return out.strip()

    return _run


def format_step_label(src: dict[str, Any]) -> str:
    """Render a compact status label from an `agy` step_update payload."""
    stype = str(src.get("step_type") or "").strip().lower()
    if stype in IGNORED_STEP_TYPES:
        return ""
    tname = str(src.get("tool_name") or src.get("tool") or "").strip()
    if stype == "tool" or tname:
        return _format_tool_label(src, tname)
    if stype == "agent_response":
        return "✍️ Replying …" if src.get("text_delta") else "🟣 Thinking …"
    return str(src.get("summary") or stype or src.get("status") or "Working …")[:56]


def _unquote_arg(val: Any) -> str:
    if not isinstance(val, str):
        return str(val or "").strip()
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            unwrapped = json.loads(s)
            if isinstance(unwrapped, str):
                return unwrapped.strip()
        except Exception:
            return s[1:-1].strip()
    return s


def _format_tool_from_params(tname: str, params: dict[str, Any] | None) -> str:
    p = params if isinstance(params, dict) else {}
    if tname == "invoke_subagent":
        role = _unquote_arg(p.get("Role"))
        return f"🤖 Launching {role[:46]}" if role else "🤖 Launching Subagent"
    if tname == "manage_subagents":
        act = _unquote_arg(p.get("Action"))
        return f"🤖 Subagents ({act[:24]})" if act else "🤖 Subagents"
    if tname == "run_workflow":
        desc = _unquote_arg(p.get("Description"))
        return f"🔀 {desc[:52]}" if desc else "🔀 Workflow"
    if tname == "schedule":
        return "⏱️ Timer/Schedule"
    if tname == "call_mcp_tool":
        srv, tool = _unquote_arg(p.get("ServerName")), _unquote_arg(p.get("ToolName"))
        return f"🔌 {f'{srv}:{tool}' if (srv and tool) else (tool or srv or 'MCP')}"[:56]
    detail = _unquote_arg(p.get("toolSummary"))
    if not detail and p.get("Path"):
        path_s = _unquote_arg(p.get("Path"))
        detail = os.path.basename(path_s) if path_s else ""
    if tname == "run_command":
        icon = "⚙️"
    elif tname in READ_TOOLS:
        icon = "🔎"
    elif tname in EDIT_TOOLS:
        icon = "✏️"
    else:
        icon = "🔧"
    return f"{icon} {(detail or tname or 'Tool')[:56]}"


def _format_tool_label(src: dict[str, Any], tname: str) -> str:
    info = src.get("tool_info")
    params = info.get("parameters") if isinstance(info, dict) else None
    return _format_tool_from_params(tname, params if isinstance(params, dict) else None)


def _fmt_elapsed(sec: float) -> str:
    s = max(0, int(sec))
    if s < 60:
        return f"{s}s"
    m, rem = divmod(s, 60)
    if m < 60:
        return f"{m}m {rem:02d}s"
    h, m_rem = divmod(m, 60)
    return f"{h}h {m_rem:02d}m"


def _read_jsonl_tail(
    path: pathlib.Path, max_bytes: int = 131072, *, root: pathlib.Path | None = None
) -> tuple[list[dict[str, Any]], float]:
    try:
        if path.is_symlink() or not path.is_file():
            return [], 0.0
        resolved = path.resolve()
        if root is not None and not resolved.is_relative_to(root):
            return [], 0.0
        st = resolved.stat()
        with resolved.open("rb") as fh:
            if st.st_size > max_bytes:
                fh.seek(st.st_size - max_bytes)
                fh.readline()
            raw = fh.read(max_bytes).decode("utf-8", "replace")
    except OSError:
        return [], 0.0
    out: list[dict[str, Any]] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out, float(st.st_mtime)


def _turn_entries(entries: list[dict[str, Any]], turn_iso: str) -> list[dict[str, Any]]:
    last_ui = -1
    for i, obj in enumerate(entries):
        if str(obj.get("type") or "") == "USER_INPUT":
            last_ui = i
    if last_ui >= 0:
        ui_ts = str(entries[last_ui].get("created_at") or "")
        if turn_iso and ui_ts and ui_ts < turn_iso:
            return []
        return entries[last_ui + 1 :]
    if not turn_iso:
        return entries
    return [obj for obj in entries if str(obj.get("created_at") or "") >= turn_iso]


def _extract_children(entries: list[dict[str, Any]], parent_sid: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    pending_roles: list[str] = []
    last_cmd = "Background-Task"
    subs: dict[str, dict[str, Any]] = {}
    tasks: dict[str, dict[str, Any]] = {}
    for obj in entries:
        etype = str(obj.get("type") or "")
        content = str(obj.get("content") or "")
        if etype == "PLANNER_RESPONSE":
            for tc in obj.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                tname = str(tc.get("name") or "")
                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                if tname == "invoke_subagent":
                    pending_roles.append(_unquote_arg(args.get("Role")) or "Subagent")
                elif tname == "run_command":
                    last_cmd = _unquote_arg(args.get("toolSummary")) or "Background-Task"
        elif etype == "GENERIC":
            if "Created the following subagent" in content and (m := _SUBAGENT_ID_RE.search(content)):
                sub_id = m.group(1)
                if is_safe_doc_id(sub_id) and sub_id not in subs:
                    role = pending_roles.pop(0) if pending_roles else "Subagent"
                    subs[sub_id] = {"id": sub_id, "role": role[:48], "done": False}
            elif (tm := _TASK_ID_RE.search(content)):
                full_tid = tm.group(1)
                if full_tid.startswith(f"{parent_sid}/"):
                    tid = full_tid.split("/", 1)[1]
                    tasks.setdefault(tid, {"id": tid, "full_id": full_tid, "label": last_cmd[:48], "done": False})
        elif etype == "SYSTEM_MESSAGE":
            for sm in _SENDER_RE.finditer(content):
                sender = sm.group(1)
                if sender in subs:
                    subs[sender]["done"] = True
                elif sender.startswith(f"{parent_sid}/"):
                    tid = sender.split("/", 1)[1]
                    if tid in tasks:
                        tasks[tid]["done"] = True
    return list(subs.values())[-6:], list(tasks.values())[-4:]


def _inspect_subagent_state(brain_dir: pathlib.Path, sub: dict[str, Any], now_wall: float) -> tuple[dict[str, Any], float]:
    sub_id = str(sub["id"])
    role = str(sub.get("role") or "Subagent")
    if sub.get("done"):
        return {"who": role, "kind": "subagent", "state": "done", "detail": "✅ Done", "age_s": 0}, 0.0
    tpath = brain_dir / sub_id / ".system_generated" / "logs" / "transcript.jsonl"
    entries, mtime = _read_jsonl_tail(tpath, max_bytes=16384, root=brain_dir)
    detail = "🟣 Starting …"
    for obj in reversed(entries):
        if str(obj.get("type") or "") != "PLANNER_RESPONSE":
            continue
        tcs = [tc for tc in (obj.get("tool_calls") or []) if isinstance(tc, dict)]
        if tcs:
            last_tc = tcs[-1]
            args = last_tc.get("args") if isinstance(last_tc.get("args"), dict) else None
            detail = _format_tool_from_params(str(last_tc.get("name") or ""), args)
        elif str(obj.get("content") or "").strip():
            detail = "✅ Reporting result …"
        else:
            detail = "🟣 Thinking …"
        break
    age_s = max(0, int(now_wall - mtime)) if mtime > 0 else 0
    return {"who": role, "kind": "subagent", "state": "running", "detail": detail[:72], "age_s": age_s}, mtime


def _inspect_task_state(
    brain_dir: pathlib.Path, parent_sid: str, task: dict[str, Any], now_wall: float
) -> tuple[dict[str, Any], float]:
    label = str(task.get("label") or "Background-Task")
    if task.get("done"):
        return {"who": label, "kind": "task", "state": "done", "detail": "✅ Done", "age_s": 0}, 0.0
    lpath = brain_dir / parent_sid / ".system_generated" / "tasks" / f"{task['id']}.log"
    mtime = 0.0
    try:
        if not lpath.is_symlink() and lpath.is_file():
            resolved = lpath.resolve()
            if resolved.is_relative_to(brain_dir):
                mtime = float(resolved.stat().st_mtime)
    except OSError:
        mtime = 0.0
    age_s = max(0, int(now_wall - mtime)) if mtime > 0 else 0
    return {"who": label, "kind": "task", "state": "running", "detail": "⚙️ Running in background", "age_s": age_s}, mtime


def collect_live_workers(
    brain_dir: pathlib.Path | None,
    parent_sid: str,
    *,
    turn_iso: str,
    elapsed_s: float,
    main_step: str,
    now_wall: float | None = None,
) -> tuple[list[dict[str, Any]], float, str]:
    """Read-only inspection of active subagents and background tasks for live chat feedback."""
    now_w = time.time() if now_wall is None else now_wall
    child_workers: list[dict[str, Any]] = []
    max_mtime = 0.0
    if brain_dir and parent_sid and is_safe_doc_id(parent_sid):
        p_entries, p_mtime = _read_jsonl_tail(
            brain_dir / parent_sid / ".system_generated" / "logs" / "transcript.jsonl", root=brain_dir,
        )
        if p_mtime > max_mtime:
            max_mtime = p_mtime
        subs, tasks = _extract_children(_turn_entries(p_entries, turn_iso), parent_sid)
        for sub in subs:
            w, mt = _inspect_subagent_state(brain_dir, sub, now_w)
            child_workers.append(w)
            if mt > max_mtime:
                max_mtime = mt
        for task in tasks:
            w, mt = _inspect_task_state(brain_dir, parent_sid, task, now_w)
            child_workers.append(w)
            if mt > max_mtime:
                max_mtime = mt
    active_children = [w for w in child_workers if w.get("state") == "running"]
    el_str = _fmt_elapsed(elapsed_s)
    if active_children:
        main_detail = f"Waiting on {len(active_children)} active worker(s) …"
        main_state = "waiting"
        head = f"⏱ {el_str} · {len(active_children)} active · {active_children[0]['who'][:26]}: {active_children[0]['detail']}"
    else:
        main_detail = (main_step or "🟣 Thinking …")[:72]
        main_state = "running"
        head = f"⏱ {el_str} · {main_detail}"
    workers = [
        {"who": "Octo Brain", "kind": "main", "state": main_state, "detail": main_detail[:72], "elapsed_s": max(0, int(elapsed_s))},
        *child_workers[:7],
    ]
    return workers, max_mtime, head[:180]


def _close_pipes(*pipes: Any) -> None:
    for pipe in pipes:
        if pipe:
            try:
                pipe.close()
            except Exception:
                pass


def _consume_stream_event(
    ev: dict[str, Any],
    state: dict[str, Any],
    *,
    state_lock: threading.Lock | None = None,
    on_status: Callable[[str], None] | None = None,
) -> None:
    etype = str(ev.get("event") or ev.get("type") or "")
    sub = ev.get(etype) if etype in ("result", "step_update", "error") and isinstance(ev.get(etype), dict) else None
    sid = str((sub or ev).get("conversation_id") or ev.get("conversation_id") or ev.get("session_id") or "").strip()
    if sid and is_safe_doc_id(sid):
        if state_lock is not None:
            with state_lock:
                state["session_id"] = sid
        else:
            state["session_id"] = sid
    if etype == "result":
        _consume_result_event(ev, sub, state)
    elif etype == "error":
        state["result_err"] = str((sub or ev).get("message") or (sub or ev).get("error") or "agy_error")
    elif etype in ("assistant", "message") and isinstance(ev.get("text"), str) and ev["text"]:
        state["msg_chunks"].append(ev["text"])
    elif etype == "step_update":
        _consume_step_event(sub or ev, state, state_lock=state_lock, on_status=on_status)


def _consume_result_event(ev: dict[str, Any], sub: dict[str, Any] | None, state: dict[str, Any]) -> None:
    if sub is not None:
        if isinstance(sub.get("response"), str) and sub["response"].strip():
            state["final_text"] = sub["response"].strip()
        if sub.get("error"):
            state["result_err"] = str(sub["error"])
        elif str(sub.get("status") or "").upper() == "ERROR":
            state["result_err"] = state["result_err"] or "agy_result_error"
    elif isinstance(ev.get("result"), str) and ev["result"].strip():
        state["final_text"] = ev["result"].strip()


def _consume_step_event(
    src: dict[str, Any],
    state: dict[str, Any],
    *,
    state_lock: threading.Lock | None = None,
    on_status: Callable[[str], None] | None = None,
) -> None:
    if isinstance(src.get("text_delta"), str) and src["text_delta"]:
        state["delta_chunks"].append(src["text_delta"])
    lbl = format_step_label(src)
    if state_lock is not None:
        with state_lock:
            steps: list[str] = state["steps"]
            changed = bool(lbl and (not steps or steps[-1] != lbl))
            if changed:
                steps.append(lbl)
            tail = list(steps[-4:])
    else:
        steps = state["steps"]
        changed = bool(lbl and (not steps or steps[-1] != lbl))
        if changed:
            steps.append(lbl)
        tail = list(steps[-4:])
    if on_status and tail and (changed or (time.monotonic() - state["last_ping"]) >= 1.0):
        on_status(" → ".join(tail)[:180])
        state["last_ping"] = time.monotonic()


def _start_monitors(
    proc: subprocess.Popen[str],
    *,
    proc_lock: threading.Lock,
    done_ev: threading.Event,
    timeout_s: int,
    idle_timeout_s: float = 0.0,
    last_activity: list[float] | None = None,
    watch_s: float,
    max_stderr: int,
    is_cancelled: Callable[[], bool] | None,
    check_blocked: Callable[[], Any] | None,
    on_heartbeat: Callable[[], None] | None,
    heartbeat_s: float,
    on_live_poll: Callable[[float], bool] | None = None,
    live_poll_s: float = LIVE_POLL_INTERVAL_S,
) -> tuple[threading.Thread, threading.Thread, list[str], dict[str, Any]]:
    err_buf: list[str] = []
    err_len = [0]
    abort: dict[str, Any] = {"cancelled": False, "timed_out": False, "idle_timed_out": False, "blocked": None}
    t0 = time.monotonic()
    last_hb = [t0]
    last_poll = [0.0]

    def _drain_stderr() -> None:
        if not proc.stderr:
            return
        try:
            for chunk in iter(lambda: proc.stderr.read(2048), ""):
                if err_len[0] < max_stderr:
                    piece = chunk[: max_stderr - err_len[0]]
                    err_buf.append(piece)
                    err_len[0] += len(piece)
        except Exception:
            pass

    def _watchdog() -> None:
        while not done_ev.wait(watch_s):
            if proc.poll() is not None:
                return
            now_m = time.monotonic()
            if on_live_poll and (now_m - last_poll[0]) >= live_poll_s:
                last_poll[0] = now_m
                try:
                    if on_live_poll(now_m - t0) and last_activity is not None:
                        last_activity[0] = now_m
                except Exception:
                    pass
            if timeout_s > 0 and (now_m - t0) > timeout_s:
                abort["timed_out"] = True
            elif idle_timeout_s > 0 and last_activity is not None and (now_m - last_activity[0]) > idle_timeout_s:
                abort["idle_timed_out"] = True
            elif is_cancelled and is_cancelled():
                abort["cancelled"] = True
            elif check_blocked and (blk := check_blocked()):
                abort["blocked"] = blk
            else:
                if on_heartbeat and (now_m - last_hb[0]) >= heartbeat_s:
                    last_hb[0] = now_m
                    try:
                        on_heartbeat()
                    except Exception:
                        pass
                continue
            kill_proc_group(proc, proc_lock)
            return

    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_wd = threading.Thread(target=_watchdog, daemon=True)
    t_err.start()
    t_wd.start()
    return t_err, t_wd, err_buf, abort


def _make_live_poller(
    brain_dir: pathlib.Path | None,
    state: dict[str, Any],
    state_lock: threading.Lock,
    done_ev: threading.Event,
    *,
    turn_iso: str,
    start_wall: float,
    on_live: Callable[[dict[str, Any]], None] | None,
    on_status: Callable[[str], None] | None,
) -> Callable[[float], bool]:
    last_mt = [start_wall]
    last_sig = [""]

    def _poll(elapsed_s: float) -> bool:
        if done_ev.is_set():
            return False
        with state_lock:
            cur_sid = str(state["session_id"] or "")
            main_step = state["steps"][-1] if state["steps"] else ""
        workers, max_mt, head = collect_live_workers(
            brain_dir, cur_sid, turn_iso=turn_iso, elapsed_s=elapsed_s, main_step=main_step,
        )
        progressed = max_mt > last_mt[0]
        if progressed:
            last_mt[0] = max_mt
        if done_ev.is_set():
            return progressed
        if on_live:
            sig = json.dumps([head, workers], ensure_ascii=False)
            if sig != last_sig[0]:
                last_sig[0] = sig
                on_live({"stream_status": head, "live_workers": workers})
        elif on_status and len(workers) > 1:
            on_status(head)
        return progressed

    return _poll


def _resolve_runner_timeouts(cfg: dict[str, Any], readonly: bool) -> tuple[int, float, pathlib.Path | None]:
    default_to = RUNNER_TIMEOUT_S if readonly else AGENT_TIMEOUT_S
    if "timeout_s" in cfg:
        raw_to = cfg["timeout_s"]
        timeout_s = 0 if raw_to in (0, None, "") else max(5, int(raw_to))
    else:
        timeout_s = default_to
    if "idle_timeout_s" in cfg:
        raw_idle = cfg["idle_timeout_s"]
        idle_timeout_s = 0.0 if raw_idle in (0, None, "") else max(0.0, float(raw_idle))
    else:
        idle_timeout_s = float(AGENT_IDLE_TIMEOUT_S)
    raw_bd = cfg["brain_dir"] if "brain_dir" in cfg else DEFAULT_BRAIN_DIR
    brain_dir = pathlib.Path(os.path.expanduser(str(raw_bd))).resolve() if str(raw_bd or "").strip() else None
    return timeout_s, idle_timeout_s, brain_dir


def _run_agy_subprocess(
    argv: list[str],
    *,
    cwd: str | None,
    timeout_s: int,
    idle_timeout_s: float = 0.0,
    watch_s: float,
    initial_sid: str = "",
    max_stderr: int = MAX_STDERR_BYTES,
    capture_raw_lines: bool = False,
    brain_dir: pathlib.Path | None = None,
    on_status: Callable[[str], None] | None = None,
    on_live: Callable[[dict[str, Any]], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    check_blocked: Callable[[], Any] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    heartbeat_s: float = 45.0,
) -> dict[str, Any]:
    proc = subprocess.Popen(
        argv,
        cwd=cwd if (cwd and os.path.isdir(cwd)) else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        start_new_session=True,
    )
    done_ev, proc_lock, state_lock = threading.Event(), threading.Lock(), threading.Lock()
    last_activity = [time.monotonic()]
    turn_iso = (datetime.now(timezone.utc) - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    state: dict[str, Any] = {
        "session_id": initial_sid, "final_text": "", "result_err": "",
        "delta_chunks": [], "msg_chunks": [], "steps": [], "raw_lines": [], "last_ping": 0.0,
    }
    poller = _make_live_poller(
        brain_dir, state, state_lock, done_ev, turn_iso=turn_iso, start_wall=time.time(),
        on_live=on_live, on_status=on_status,
    ) if (brain_dir or on_live) else None
    live_poll_s = max(0.05, watch_s) if watch_s < 1.0 else LIVE_POLL_INTERVAL_S
    t_err, t_wd, err_buf, abort = _start_monitors(
        proc, proc_lock=proc_lock, done_ev=done_ev, timeout_s=timeout_s, idle_timeout_s=idle_timeout_s,
        last_activity=last_activity, watch_s=watch_s, max_stderr=max_stderr, is_cancelled=is_cancelled,
        check_blocked=check_blocked, on_heartbeat=on_heartbeat, heartbeat_s=heartbeat_s,
        on_live_poll=poller, live_poll_s=live_poll_s,
    )
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            s = line.strip()
            if not s:
                continue
            last_activity[0] = time.monotonic()
            try:
                ev = json.loads(s)
            except Exception:
                if capture_raw_lines and len(state["raw_lines"]) < 32:
                    state["raw_lines"].append(s[:512])
                continue
            if isinstance(ev, dict):
                _consume_stream_event(ev, state, state_lock=state_lock, on_status=on_status)
        with proc_lock:
            rc = proc.wait(timeout=5) if proc.poll() is None else int(proc.returncode or 0)
    except subprocess.TimeoutExpired:
        kill_proc_group(proc, proc_lock)
        rc = int(proc.returncode or -9)
    finally:
        done_ev.set()
        t_wd.join(timeout=3.0)
        kill_proc_group(proc, proc_lock)
        t_err.join(timeout=1.0)
        _close_pipes(proc.stdout, proc.stderr)
    return {"rc": rc, "abort": abort, "err_txt": "".join(err_buf).strip(), "state": state}


def build_agy_runner(cfg: dict[str, Any]) -> Callable[..., dict[str, Any]]:
    """Build a streaming `agy` CLI runner with stderr drain, watchdog (timeout/cancel/E-STOP)."""
    raw_cmd = cfg.get("cmd")
    has_agy_cmd = isinstance(raw_cmd, list) and bool(raw_cmd) and pathlib.Path(str(raw_cmd[0])).name == "agy"
    cmd_agy = str(raw_cmd[0]).strip() if has_agy_cmd else ""
    agy_bin = str(cfg.get("agy_bin") or cmd_agy or shutil.which("agy") or os.path.expanduser("~/.local/bin/agy"))
    readonly = cfg.get("readonly") is True
    cwd = os.path.expanduser(str(cfg.get("cwd") or (tempfile.gettempdir() if readonly else "~")))
    def_name = "agy_readonly_settings.json" if readonly else "agy_agent_settings.json"
    def_sp = str(CORE_DIR.parent / "config" / def_name)
    raw_sp = cfg.get("settings_path") if "settings_path" in cfg else def_sp
    settings_path = os.path.expanduser(str(raw_sp or ""))
    timeout_s, idle_timeout_s, brain_dir = _resolve_runner_timeouts(cfg, readonly)
    watch_s = float(cfg.get("watchdog_interval_s") or WATCHDOG_INTERVAL_S)
    models_cfg = list(cfg.get("models") or DEFAULT_MODELS)
    allowed_models = {
        str(m.get("id") or "").strip()
        for m in models_cfg
        if isinstance(m, dict) and is_safe_doc_id(str(m.get("id") or "").strip())
    }

    def _run(
        prompt: str,
        *,
        model: str = "",
        effort: str = "",
        session_id: str = "",
        on_status: Callable[[str], None] | None = None,
        on_live: Callable[[dict[str, Any]], None] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        check_blocked: Callable[[], str | None] | None = None,
    ) -> dict[str, Any]:
        if settings_path and not os.path.isfile(settings_path):
            raise RuntimeError(f"agy_settings_missing:{settings_path}")
        rmodel, reffort = resolve_agy_model(model, effort, allowed_models=allowed_models or None)
        raw_sid = str(session_id or "").strip()
        safe_sid = "" if readonly else (raw_sid if is_safe_doc_id(raw_sid) else "")
        cmd = [
            agy_bin, "-p", prompt, "--model", rmodel, "--effort", reffort,
            *(["--sandbox"] if readonly else ["--mode", "accept-edits"]),
            "--output-format", "stream-json", "--disable-slash-commands", "--print-timeout", f"{timeout_s}s",
            *(["--settings", settings_path] if settings_path else []),
            *(["--conversation", safe_sid] if safe_sid else []),
        ]
        res = _run_agy_subprocess(
            cmd, cwd=cwd, timeout_s=timeout_s, idle_timeout_s=idle_timeout_s, watch_s=watch_s,
            initial_sid=safe_sid, brain_dir=brain_dir, on_status=on_status, on_live=on_live,
            is_cancelled=is_cancelled, check_blocked=check_blocked,
        )
        abort, state, rc, err_txt = res["abort"], res["state"], res["rc"], res["err_txt"]
        out_sid = state["session_id"]
        if abort["blocked"]:
            return {"text": "", "session_id": out_sid, "cancelled": False, "blocked": str(abort["blocked"])}
        if abort["cancelled"]:
            return {"text": "", "session_id": out_sid, "cancelled": True, "blocked": None}
        if abort["idle_timed_out"]:
            raise RuntimeError(f"agy_idle_timeout_{idle_timeout_s:g}s")
        if abort["timed_out"]:
            raise RuntimeError(f"agy_timeout_{timeout_s}s")
        text = (state["final_text"] or "".join(state["delta_chunks"]) or "\n".join(state["msg_chunks"])).strip()
        if state["result_err"] or rc != 0 or (not text and err_txt):
            detail = (state["result_err"] or err_txt or "empty_output").strip()[:200]
            raise RuntimeError(f"agy_failed_rc_{rc}:{detail}")
        return {"text": text, "session_id": out_sid, "steps": state["steps"][-8:], "cancelled": False, "blocked": None}

    _run._supports_controls = True  # type: ignore[attr-defined]
    return _run


def _validate_heal_cwd(raw_dir: str) -> tuple[str, str]:
    """Fail closed if heal workspace is missing, overlaps Octo core/home, or targets skills/gates/dotdirs."""
    raw = str(raw_dir or "").strip()
    if not raw:
        return "", "Heal working directory missing (fail-closed: repo_dir required)."
    try:
        p = pathlib.Path(raw).expanduser()
        if not p.is_dir():
            return "", f"Heal working directory missing (fail-closed): {p}"
        resolved = p.resolve()
    except OSError as exc:
        return "", f"Heal working directory unreadable (fail-closed): {exc}"
    core_root, home = CORE_DIR.parent.resolve(), pathlib.Path.home().resolve()
    if resolved in (core_root, home) or core_root in resolved.parents or resolved in core_root.parents or resolved in home.parents:
        return "", f"Heal working directory blocked (fail-closed: core/home protected): {resolved}"
    if {part.lower() for part in resolved.parts} & {"skills", "gates", ".ssh", ".aws", ".gemini", ".config"}:
        return "", f"Heal working directory blocked (fail-closed: skills/gates/config protected): {resolved}"
    return str(resolved), ""


def build_agy_heal_runner(cfg: dict[str, Any], *, max_out: int = 240) -> Callable[..., tuple[bool, str]]:
    """Build least-privilege bounded `agy` CLI runner (`accept-edits` + `stream-json` + heal settings)."""
    raw_bin = cfg.get("agy_bin") or cfg.get("bin") or shutil.which("agy") or os.path.expanduser("~/.local/bin/agy")
    binary = str(raw_bin).strip() or "agy"
    raw_m, raw_e = str(cfg.get("model") or "").strip(), str(cfg.get("effort") or "high").strip().lower()
    model, effort = resolve_agy_model(raw_m, raw_e) if raw_m else ("", raw_e if raw_e in VALID_EFFORTS else "high")
    timeout_s = max(30, min(900, int(cfg.get("timeout_s") or 300)))
    default_cwd = str(cfg.get("cwd") or "").strip()
    default_sp = str(CORE_DIR.parent / "config" / "agy_heal_settings.json")
    raw_sp = cfg["settings_path"] if "settings_path" in cfg else default_sp
    settings_path = os.path.expanduser(str(raw_sp or "").strip())

    def _run(
        prompt: str,
        *,
        cwd: str = "",
        check_blocked: Callable[[], bool] | None = None,
        on_heartbeat: Callable[[], None] | None = None,
    ) -> tuple[bool, str]:
        if check_blocked and check_blocked():
            return False, "Pause/E-STOP active — aborted."
        if not settings_path or not os.path.isfile(settings_path):
            return False, f"Heal settings missing (fail-closed): {settings_path or '<empty>'}"
        work_dir, dir_err = _validate_heal_cwd(cwd or default_cwd)
        if dir_err:
            return False, dir_err
        argv = [
            binary, "-p", f"Task:\n{prompt}", "--mode", "accept-edits",
            "--output-format", "stream-json", "--disable-slash-commands", "--print-timeout", f"{timeout_s}s",
            "--settings", settings_path,
        ]
        if model and is_safe_doc_id(model):
            argv.extend(["--model", model])
        if effort in VALID_EFFORTS:
            argv.extend(["--effort", effort])
        try:
            res = _run_agy_subprocess(
                argv,
                cwd=work_dir,
                timeout_s=timeout_s,
                watch_s=1.0,
                max_stderr=8192,
                capture_raw_lines=True,
                check_blocked=check_blocked,
                on_heartbeat=on_heartbeat,
                heartbeat_s=45.0,
            )
        except OSError as exc:
            return False, f"Heal runner failed: {exc}"
        abort, state, rc = res["abort"], res["state"], res["rc"]
        if abort["blocked"]:
            return False, "Pause/E-STOP active — self-heal aborted."
        if abort["timed_out"]:
            return False, f"Self-heal timed out after {timeout_s}s."
        err_txt = (state["result_err"] or res["err_txt"]).strip()
        text = (state["final_text"] or "\n".join(state["raw_lines"])).strip()
        ok = (rc == 0) and not state["result_err"] and (bool(text) or not err_txt)
        diag = (text.splitlines()[-1] if (ok and text) else (err_txt or text or f"rc={rc}"))[:max_out]
        return ok, diag

    return _run


def read_agy_account(token_path: str | pathlib.Path = "~/.gemini/antigravity-cli/antigravity-oauth-token-unified") -> str:
    """Read ONLY the non-secret id_token_email metadata field from the local agy OAuth file."""
    try:
        p = pathlib.Path(str(token_path or "")).expanduser()
        if p.is_symlink() or not p.is_file():
            return ""
        raw = json.loads(p.read_text(encoding="utf-8"))
        em = str(raw.get("id_token_email") or "").strip() if isinstance(raw, dict) else ""
        return em[:120] if ("@" in em and not any(c.isspace() for c in em)) else ""
    except Exception:
        return ""
