#!/usr/bin/env python3
"""Stage 6 tests: Safe 1-click self-update (`core/octo_update.py`, CLI, Board API & fail-closed guards)."""
from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for _p in (REPO_ROOT / "core", REPO_ROOT / "board"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as board_app  # noqa: E402
import mcp_connect  # noqa: E402
import octo_store  # noqa: E402
import octo_update  # noqa: E402
import store as board_store  # noqa: E402


def _git(cwd: pathlib.Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    })
    res = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env, check=True)
    return res.stdout.strip()


def _make_remote_and_clone(td: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    remote = td / "remote.git"
    seed = td / "seed"
    clone = td / "clone"
    remote.mkdir()
    _git(remote, "init", "--bare", "-b", "main")
    _git(td, "clone", str(remote), str(seed))
    (seed / "app.txt").write_text("v1\n", encoding="utf-8")
    _git(seed, "add", "app.txt")
    _git(seed, "commit", "-m", "init v1")
    _git(seed, "push", "-u", "origin", "main")
    _git(td, "clone", str(remote), str(clone))
    return remote, seed, clone


def _push_v2(seed: pathlib.Path, content: str = "v2\n", msg: str = "feat: bump v2") -> str:
    (seed / "app.txt").write_text(content, encoding="utf-8")
    _git(seed, "add", "app.txt")
    _git(seed, "commit", "-m", msg)
    _git(seed, "push", "origin", "main")
    return _git(seed, "rev-parse", "HEAD")


def _wsgi_call(
    wsgi_app: board_app.BoardApp,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    cookie: str = "",
    origin: str = "http://127.0.0.1:8787",
) -> tuple[int, dict[str, Any]]:
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    env = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "SERVER_NAME": "127.0.0.1",
        "SERVER_PORT": "8787",
        "HTTP_HOST": "127.0.0.1:8787",
        "wsgi.url_scheme": "http",
        "wsgi.input": io.BytesIO(raw),
        "CONTENT_LENGTH": str(len(raw)),
        "CONTENT_TYPE": "application/json",
    }
    if cookie:
        env["HTTP_COOKIE"] = cookie
    if origin:
        env["HTTP_ORIGIN"] = origin
    captured: list[str] = []

    def start_response(status: str, headers: list[tuple[str, str]]) -> None:
        captured.append(status)

    chunks = wsgi_app(env, start_response)
    code = int(captured[0].split(" ", 1)[0])
    data = json.loads(b"".join(chunks).decode("utf-8") or "{}")
    return code, data


class TestOctoUpdateCore(unittest.TestCase):
    def test_check_up_to_date_and_behind_commits(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            td = pathlib.Path(raw_td)
            _, seed, clone = _make_remote_and_clone(td)
            rc0, st0 = octo_update.check_update(clone)
            self.assertEqual(rc0, 0)
            self.assertTrue(st0["up_to_date"])
            self.assertFalse(st0["can_update"])
            self.assertEqual(st0["behind"], 0)

            _push_v2(seed, "v2\n", "feat: add shiny update")
            rc1, st1 = octo_update.check_update(clone)
            self.assertEqual(rc1, 0)
            self.assertFalse(st1["up_to_date"])
            self.assertTrue(st1["can_update"])
            self.assertEqual(st1["behind"], 1)
            self.assertTrue(any("add shiny update" in c for c in st1["commits"]))

    def test_apply_happy_path_audit_and_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            td = pathlib.Path(raw_td)
            _, seed, clone = _make_remote_and_clone(td)
            old_sha = _git(clone, "rev-parse", "HEAD")
            new_sha = _push_v2(seed, "v2-clean\n", "feat: release v2")
            st = octo_store.OctoStore(db_path=str(td / "octo.db"))

            restarted_cmds: list[list[str]] = []
            git_cmds: list[list[str]] = []
            spawned_cmds: list[list[str]] = []

            def fake_run(cmd: list[str], cwd: pathlib.Path, timeout: int = 25) -> tuple[int, str, str]:
                if cmd[0] == "systemctl":
                    restarted_cmds.append(cmd)
                    if "is-active" in cmd:
                        return 0, "active\n", ""
                    return 0, "", ""
                if cmd[0] == "git":
                    git_cmds.append(cmd)
                return octo_update._default_run(cmd, cwd, timeout)

            def fake_spawn(cmd: list[str], cwd: pathlib.Path) -> None:
                spawned_cmds.append(cmd)

            rc, out = octo_update.apply_update(
                clone,
                store=st,
                verify_cmd=[sys.executable, "-c", "raise SystemExit(0)"],
                runner=fake_run,
                spawn_fn=fake_spawn,
                has_systemctl=True,
            )
            self.assertEqual(rc, 0, out)
            self.assertTrue(out["ok"])
            self.assertTrue(out["updated"])
            self.assertEqual(out["old_sha"], old_sha[:7])
            self.assertEqual(out["new_sha"], new_sha[:7])
            self.assertEqual((clone / "app.txt").read_text(encoding="utf-8"), "v2-clean\n")
            # Exactly one fetch and local ff-only merge on exact fetched SHA (zero second pull/fetch)
            self.assertEqual(sum(1 for c in git_cmds if c[:2] == ["git", "fetch"]), 1)
            self.assertFalse(any(c[:2] == ["git", "pull"] for c in git_cmds))
            self.assertIn(["git", "merge", "--ff-only", "--quiet", new_sha], git_cmds)
            self.assertEqual(out["restarted"], ["octo-worker.service", "octo-chat.service"])
            self.assertEqual(out["restart_failed"], [])
            self.assertTrue(out["board_restarting"])
            self.assertEqual(len(spawned_cmds), 1)
            self.assertIn("--restart-board-delay", spawned_cmds[0])
            # Audit receipt written to SQLite activity/*
            acts = st.list_col("activity")
            self.assertTrue(any(d.get("kind") == "system_update" and d.get("status") == "GREEN" and d.get("new_sha") == new_sha[:7] for d in acts))

    def test_restart_failure_and_spawn_oserror_reported_honestly(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            td = pathlib.Path(raw_td)
            _, seed, clone = _make_remote_and_clone(td)
            _push_v2(seed, "v2-restart-err\n", "feat: restart err test")
            st = octo_store.OctoStore(db_path=str(td / "octo.db"))

            def failing_sys_run(cmd: list[str], cwd: pathlib.Path, timeout: int = 25) -> tuple[int, str, str]:
                if cmd[0] == "systemctl":
                    if "is-active" in cmd:
                        return 0, "active\n", ""
                    if "octo-chat.service" in cmd:
                        return 1, "", "failed"
                    return 0, "", ""
                return octo_update._default_run(cmd, cwd, timeout)

            def failing_spawn(cmd: list[str], cwd: pathlib.Path) -> None:
                raise OSError("spawn blocked")

            rc, out = octo_update.apply_update(
                clone,
                store=st,
                verify_cmd=[sys.executable, "-c", "raise SystemExit(0)"],
                runner=failing_sys_run,
                spawn_fn=failing_spawn,
                has_systemctl=True,
            )
            self.assertEqual(rc, 1)
            self.assertFalse(out["ok"])
            self.assertEqual(out["error"], "service_restart_failed")
            self.assertTrue(out["updated"])
            self.assertFalse(out["board_restarting"])
            self.assertEqual(out["restart_failed"], ["octo-chat.service", "octo-board.service"])
            acts = st.list_col("activity")
            self.assertTrue(any(d.get("status") == "NEEDS_OWNER" and "octo-chat.service" in (d.get("restart_failed") or []) for d in acts))

    def test_git_status_failure_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            td = pathlib.Path(raw_td)
            _, seed, clone = _make_remote_and_clone(td)
            _push_v2(seed, "v2\n", "feat: upstream")

            def broken_status_run(cmd: list[str], cwd: pathlib.Path, timeout: int = 25) -> tuple[int, str, str]:
                if cmd[:2] == ["git", "status"]:
                    return 128, "", "fatal: index.lock exists"
                return octo_update._default_run(cmd, cwd, timeout)

            rc, out = octo_update.apply_update(clone, runner=broken_status_run, restart_services=False)
            self.assertEqual(rc, 1)
            self.assertEqual(out["error"], "git_status_failed")
            self.assertEqual((clone / "app.txt").read_text(encoding="utf-8"), "v1\n")

    def test_apply_rolls_back_when_verify_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            td = pathlib.Path(raw_td)
            _, seed, clone = _make_remote_and_clone(td)
            old_sha = _git(clone, "rev-parse", "HEAD")
            _push_v2(seed, "broken-v2\n", "feat: broken commit")
            spawned: list[list[str]] = []

            rc, out = octo_update.apply_update(
                clone,
                verify_cmd=[sys.executable, "-c", "import sys; sys.stderr.write('guard fail'); raise SystemExit(1)"],
                spawn_fn=lambda cmd, _cwd: spawned.append(cmd),
                has_systemctl=True,
            )
            self.assertEqual(rc, 1)
            self.assertFalse(out["ok"])
            self.assertEqual(out["error"], "update_verification_failed_rolled_back")
            self.assertTrue(out["rolled_back"])
            self.assertEqual(_git(clone, "rev-parse", "HEAD"), old_sha)
            self.assertEqual((clone / "app.txt").read_text(encoding="utf-8"), "v1\n")
            self.assertEqual(spawned, [])

    def test_apply_refuses_dirty_diverged_and_not_aus(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            td = pathlib.Path(raw_td)
            _, seed, clone = _make_remote_and_clone(td)
            _push_v2(seed, "v2\n", "feat: upstream")
            st = octo_store.OctoStore(db_path=str(td / "octo.db"))

            # 1) NOT-AUS blocks fail-closed before touching git
            st.set_doc("stopps/all", {"scope": "all", "active": True})
            rc_stop, out_stop = octo_update.apply_update(clone, store=st, restart_services=False)
            self.assertEqual(rc_stop, 1)
            self.assertEqual(out_stop["error"], "blocked_by_not_aus")
            st.set_doc("stopps/all", {"scope": "all", "active": False})

            # 2) Dirty working tree refused without overwriting local edits
            (clone / "app.txt").write_text("local-uncommitted\n", encoding="utf-8")
            rc_dirty, out_dirty = octo_update.apply_update(clone, store=st, restart_services=False)
            self.assertEqual(rc_dirty, 1)
            self.assertEqual(out_dirty["error"], "working_tree_dirty")
            self.assertEqual((clone / "app.txt").read_text(encoding="utf-8"), "local-uncommitted\n")

            # 3) Diverged branch refused (ff-only required)
            _git(clone, "add", "app.txt")
            _git(clone, "commit", "-m", "local commit")
            rc_div, out_div = octo_update.apply_update(clone, store=st, restart_services=False)
            self.assertEqual(rc_div, 1)
            self.assertEqual(out_div["error"], "branch_diverged_ff_only_required")

    def test_non_git_and_no_upstream_and_delayed_restart(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            td = pathlib.Path(raw_td)
            rc_ng, out_ng = octo_update.check_update(td)
            self.assertEqual(rc_ng, 1)
            self.assertEqual(out_ng["error"], "not_a_git_repo")

            repo = td / "no_up"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            (repo / "f.txt").write_text("x\n", encoding="utf-8")
            _git(repo, "add", "f.txt")
            _git(repo, "commit", "-m", "init")
            rc_nu, out_nu = octo_update.check_update(repo)
            self.assertEqual(rc_nu, 1)
            self.assertEqual(out_nu["error"], "no_upstream_configured")

            seen: list[list[str]] = []
            rc_d, out_d = octo_update.restart_board_delayed(
                0.01,
                runner=lambda cmd, _cwd, _to=15: (seen.append(cmd) or 0, "", ""),
            )
            self.assertEqual(rc_d, 0)
            self.assertTrue(out_d["ok"])
            self.assertEqual(seen, [["systemctl", "--user", "restart", "--no-block", "octo-board.service"]])


class TestBoardUpdateEndpoints(unittest.TestCase):
    def test_board_update_auth_csrf_not_aus_and_happy_path(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            td = pathlib.Path(raw_td)
            st = board_store.SQLiteBoardStore(db_path=str(td / "octo.db"))
            calls: list[list[str]] = []

            def stub_runner(args: list[str], _stdin: str = "") -> tuple[int, dict[str, Any]]:
                calls.append(args)
                if args == ["update"]:
                    return 0, {"ok": True, "branch": "v4-slim", "head": "1111111", "upstream_head": "2222222", "behind": 1, "ahead": 0, "dirty": False, "up_to_date": False, "can_update": True, "commits": ["2222222 feat: new"]}
                if args == ["update", "--apply"]:
                    return 0, {"ok": True, "updated": True, "old_sha": "1111111", "new_sha": "2222222", "board_restarting": True, "restarted": ["octo-worker.service"]}
                return 1, {"ok": False, "error": "unexpected"}

            bridge = mcp_connect.McpConnectBridge(runner=stub_runner)
            wsgi = board_app.BoardApp(st, secret=b"test-secret-32-bytes-0123456789", mcp_bridge=bridge)
            cookie = f"{board_app.COOKIE_NAME}={wsgi.sign_session('owner')}"

            # 1) Unauthenticated rejected
            c401, _ = _wsgi_call(wsgi, "POST", "/api/system/update/check", body={})
            self.assertEqual(c401, 401)

            # 2) Bad CSRF origin rejected
            c403, _ = _wsgi_call(wsgi, "POST", "/api/system/update/apply", body={}, cookie=cookie, origin="https://evil.example")
            self.assertEqual(c403, 403)

            # 3) Check succeeds
            c200, j200 = _wsgi_call(wsgi, "POST", "/api/system/update/check", body={}, cookie=cookie)
            self.assertEqual(c200, 200)
            self.assertEqual(j200["behind"], 1)

            # 4) Active NOT-AUS blocks apply before invoking runner
            st.set_doc("stopps", "all", {"scope": "all", "active": True})
            c409, j409 = _wsgi_call(wsgi, "POST", "/api/system/update/apply", body={}, cookie=cookie)
            self.assertEqual(c409, 409)
            self.assertEqual(j409["error"], "blocked_by_not_aus")
            self.assertEqual(calls, [["update"]])

            # 5) Resume NOT-AUS -> apply succeeds
            st.set_doc("stopps", "all", {"scope": "all", "active": False})
            c_ok, j_ok = _wsgi_call(wsgi, "POST", "/api/system/update/apply", body={}, cookie=cookie)
            self.assertEqual(c_ok, 200)
            self.assertTrue(j_ok["updated"])
            self.assertTrue(j_ok["board_restarting"])
            self.assertEqual(calls, [["update"], ["update", "--apply"]])

            # 6) /healthz exposes a unique per-instance X-Octo-Boot nonce for safe reload detection
            hdrs1: list[tuple[str, str]] = []
            wsgi({"REQUEST_METHOD": "GET", "PATH_INFO": "/healthz", "QUERY_STRING": "", "SERVER_NAME": "127.0.0.1", "SERVER_PORT": "8787", "HTTP_HOST": "127.0.0.1:8787", "wsgi.url_scheme": "http", "wsgi.input": io.BytesIO(b"")}, lambda _s, h: hdrs1.extend(h))
            boot1 = dict(hdrs1).get("X-Octo-Boot", "")
            wsgi2 = board_app.BoardApp(st, secret=b"test-secret-32-bytes-0123456789", mcp_bridge=bridge)
            hdrs2: list[tuple[str, str]] = []
            wsgi2({"REQUEST_METHOD": "GET", "PATH_INFO": "/healthz", "QUERY_STRING": "", "SERVER_NAME": "127.0.0.1", "SERVER_PORT": "8787", "HTTP_HOST": "127.0.0.1:8787", "wsgi.url_scheme": "http", "wsgi.input": io.BytesIO(b"")}, lambda _s, h: hdrs2.extend(h))
            boot2 = dict(hdrs2).get("X-Octo-Boot", "")
            self.assertTrue(len(boot1) >= 8 and boot1 != boot2)


if __name__ == "__main__":
    unittest.main()
