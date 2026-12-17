#!/usr/bin/env python3
"""octo_agy.py: Shared least-privilege `agy` CLI subprocess runner for Chat, Triage & Self-Heal.

Layer 1 adapter (depends only on Layer 0 `octo_store`):
- Single streaming JSON event parser and watchdog (timeout / cancel / NOT-AUS / heartbeat)
- Process-group cleanup (`os.killpg`) and bounded stderr draining
- Exposes `build_agy_runner` (Chat/Triage), `build_agy_heal_runner` (Self-Heal) & `default_cli_runner`
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable

from octo_store import is_safe_doc_id

CORE_DIR = pathlib.Path(__file__).resolve().parent
RUNNER_TIMEOUT_S = 90
AGENT_TIMEOUT_S = 1800
WATCHDOG_INTERVAL_S = 2.0
MAX_STDERR_BYTES = 16384

DEFAULT_MODELS = [
    {"id": "gemini-4-neon", "label": "Gemini 4 Neon (Standard)", "default_effort": "medium"},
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
    """Render a compact German status label from an `agy` step_update payload."""
    stype = str(src.get("step_type") or "").strip().lower()
    if stype in IGNORED_STEP_TYPES:
        return ""
    tname = str(src.get("tool_name") or src.get("tool") or "").strip()
    if stype == "tool" or tname:
        return _format_tool_label(src, tname)
    if stype == "agent_response":
        return "✍️ Antwortet …" if src.get("text_delta") else "🟣 Denkt nach …"
    return str(src.get("summary") or stype or src.get("status") or "Arbeitet …")[:56]


def _format_tool_label(src: dict[str, Any], tname: str) -> str:
    info = src.get("tool_info")
    params = info.get("parameters") if isinstance(info, dict) else None
    detail = ""
    if isinstance(params, dict):
        detail = str(params.get("toolSummary") or "").strip()
        if not detail and isinstance(params.get("Path"), str) and params["Path"].strip():
            detail = os.path.basename(params["Path"].strip())
    if tname == "run_command":
        icon = "⚙️"
    elif tname in READ_TOOLS:
        icon = "🔎"
    elif tname in EDIT_TOOLS:
        icon = "✏️"
    else:
        icon = "🔧"
    return f"{icon} {(detail or tname or 'Tool')[:56]}"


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
    on_status: Callable[[str], None] | None = None,
) -> None:
    etype = str(ev.get("event") or ev.get("type") or "")
    sub = ev.get(etype) if etype in ("result", "step_update", "error") and isinstance(ev.get(etype), dict) else None
    sid = str((sub or ev).get("conversation_id") or ev.get("conversation_id") or ev.get("session_id") or "").strip()
    if sid and is_safe_doc_id(sid):
        state["session_id"] = sid
    if etype == "result":
        _consume_result_event(ev, sub, state)
    elif etype == "error":
        state["result_err"] = str((sub or ev).get("message") or (sub or ev).get("error") or "agy_error")
    elif etype in ("assistant", "message") and isinstance(ev.get("text"), str) and ev["text"]:
        state["msg_chunks"].append(ev["text"])
    elif etype == "step_update":
        _consume_step_event(sub or ev, state, on_status=on_status)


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
    on_status: Callable[[str], None] | None = None,
) -> None:
    if isinstance(src.get("text_delta"), str) and src["text_delta"]:
        state["delta_chunks"].append(src["text_delta"])
    lbl = format_step_label(src)
    steps: list[str] = state["steps"]
    changed = bool(lbl and (not steps or steps[-1] != lbl))
    if changed:
        steps.append(lbl)
    if on_status and steps and (changed or (time.monotonic() - state["last_ping"]) >= 1.0):
        on_status(" → ".join(steps[-4:])[:180])
        state["last_ping"] = time.monotonic()


def _start_monitors(
    proc: subprocess.Popen[str],
    *,
    proc_lock: threading.Lock,
    done_ev: threading.Event,
    timeout_s: int,
    watch_s: float,
    max_stderr: int,
    is_cancelled: Callable[[], bool] | None,
    check_blocked: Callable[[], Any] | None,
    on_heartbeat: Callable[[], None] | None,
    heartbeat_s: float,
) -> tuple[threading.Thread, threading.Thread, list[str], dict[str, Any]]:
    err_buf: list[str] = []
    err_len = [0]
    abort: dict[str, Any] = {"cancelled": False, "timed_out": False, "blocked": None}
    t0 = time.monotonic()
    last_hb = [t0]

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
            if (now_m - t0) > timeout_s:
                abort["timed_out"] = True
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


def _run_agy_subprocess(
    argv: list[str],
    *,
    cwd: str | None,
    timeout_s: int,
    watch_s: float,
    initial_sid: str = "",
    max_stderr: int = MAX_STDERR_BYTES,
    capture_raw_lines: bool = False,
    on_status: Callable[[str], None] | None = None,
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
    done_ev, proc_lock = threading.Event(), threading.Lock()
    t_err, t_wd, err_buf, abort = _start_monitors(
        proc,
        proc_lock=proc_lock,
        done_ev=done_ev,
        timeout_s=timeout_s,
        watch_s=watch_s,
        max_stderr=max_stderr,
        is_cancelled=is_cancelled,
        check_blocked=check_blocked,
        on_heartbeat=on_heartbeat,
        heartbeat_s=heartbeat_s,
    )
    state: dict[str, Any] = {
        "session_id": initial_sid,
        "final_text": "",
        "result_err": "",
        "delta_chunks": [],
        "msg_chunks": [],
        "steps": [],
        "raw_lines": [],
        "last_ping": 0.0,
    }
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            s = line.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
            except Exception:
                if capture_raw_lines and len(state["raw_lines"]) < 32:
                    state["raw_lines"].append(s[:512])
                continue
            if isinstance(ev, dict):
                _consume_stream_event(ev, state, on_status=on_status)
        with proc_lock:
            rc = proc.wait(timeout=5) if proc.poll() is None else int(proc.returncode or 0)
    except subprocess.TimeoutExpired:
        kill_proc_group(proc, proc_lock)
        rc = int(proc.returncode or -9)
    finally:
        done_ev.set()
        t_wd.join(timeout=1.0)
        kill_proc_group(proc, proc_lock)
        t_err.join(timeout=1.0)
        _close_pipes(proc.stdout, proc.stderr)
    return {"rc": rc, "abort": abort, "err_txt": "".join(err_buf).strip(), "state": state}


def build_agy_runner(cfg: dict[str, Any]) -> Callable[..., dict[str, Any]]:
    """Build a streaming `agy` CLI runner with stderr drain, watchdog (timeout/cancel/NOT-AUS)."""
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
    timeout_s = max(5, int(cfg.get("timeout_s") or AGENT_TIMEOUT_S))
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
        ]
        if settings_path:
            cmd.extend(["--settings", settings_path])
        if safe_sid:
            cmd.extend(["--conversation", safe_sid])
        res = _run_agy_subprocess(
            cmd,
            cwd=cwd,
            timeout_s=timeout_s,
            watch_s=watch_s,
            initial_sid=safe_sid,
            on_status=on_status,
            is_cancelled=is_cancelled,
            check_blocked=check_blocked,
        )
        abort, state, rc, err_txt = res["abort"], res["state"], res["rc"], res["err_txt"]
        out_sid = state["session_id"]
        if abort["blocked"]:
            return {"text": "", "session_id": out_sid, "cancelled": False, "blocked": str(abort["blocked"])}
        if abort["cancelled"]:
            return {"text": "", "session_id": out_sid, "cancelled": True, "blocked": None}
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
        return "", "Heal-Arbeitsverzeichnis fehlt (fail-closed: repo_dir erforderlich)."
    try:
        p = pathlib.Path(raw).expanduser()
        if not p.is_dir():
            return "", f"Heal-Arbeitsverzeichnis fehlt (fail-closed): {p}"
        resolved = p.resolve()
    except OSError as exc:
        return "", f"Heal-Arbeitsverzeichnis unlesbar (fail-closed): {exc}"
    core_root, home = CORE_DIR.parent.resolve(), pathlib.Path.home().resolve()
    if resolved in (core_root, home) or core_root in resolved.parents or resolved in core_root.parents or resolved in home.parents:
        return "", f"Heal-Arbeitsverzeichnis gesperrt (fail-closed: Core/Home geschützt): {resolved}"
    if {part.lower() for part in resolved.parts} & {"skills", "gates", ".ssh", ".aws", ".gemini", ".config"}:
        return "", f"Heal-Arbeitsverzeichnis gesperrt (fail-closed: Skills/Gates/Config geschützt): {resolved}"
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
            return False, "Pause/NOT-AUS aktiv — abgebrochen."
        if not settings_path or not os.path.isfile(settings_path):
            return False, f"Heal-Settings fehlen (fail-closed): {settings_path or '<leer>'}"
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
            return False, f"Heal-Runner fehlgeschlagen: {exc}"
        abort, state, rc = res["abort"], res["state"], res["rc"]
        if abort["blocked"]:
            return False, "Pause/NOT-AUS aktiv — Self-Heal abgebrochen."
        if abort["timed_out"]:
            return False, f"Self-Heal Timeout nach {timeout_s}s."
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
