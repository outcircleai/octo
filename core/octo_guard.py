#!/usr/bin/env python3
"""octo_guard.py: OSS neutrality/secret scanner + hard mechanical LOC/file-count blocker.

Usage:
  python3 core/octo_guard.py [--history]
  python3 core/octo_guard.py --pre-push <remote> <url>

Mechanical Slim Caps (ARCHITECTURE.md Principle 6):
  - Max 650 lines per core/board code file
  - Max 20 core/board code files
  - Max 7,500 total lines across core/ + board/ code files (tests/ excluded)
"""
from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys

ZERO = "0" * 40
MAX_FILE_LINES = 650
MAX_CORE_BOARD_FILES = 20
MAX_TOTAL_LINES = 7500
COUNTED_PREFIXES = ("core/", "board/")
COUNTED_EXTS = (".py", ".js", ".html", ".css", ".webmanifest", ".sh")

BUILTIN = [
    ("e-mail address", re.compile(r"[A-Za-z0-9._%+-]+@(?!(?:example\.(?:com|org|invalid)|developer\.gserviceaccount\.com|iam\.gserviceaccount\.com|anthropic\.com)\b)[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")),
    ("absolute home path", re.compile(r"/home/(?!you\b)[a-z][a-z0-9_-]*")),
    ("path into owner projects folder", re.compile(r"~/" + "projects")),
    ("long number (project number?)", re.compile(r"(?<![0-9])[0-9]{11,}(?![0-9])")),
    ("concrete run.app address", re.compile(r"https?://[a-z0-9-]+-(?:[0-9]{6,}\.[a-z0-9-]+|[a-z0-9]{8,}-[a-z]{2}\.a)\.run\.app")),
    ("private IP address", re.compile(r"(?<![0-9.])(?:10\.[0-9]{1,3}|192\.168|172\.(?:1[6-9]|2[0-9]|3[01]))\.[0-9]{1,3}\.[0-9]{1,3}(?![0-9])")),
    ("secret: Google API key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("secret: Google OAuth client secret", re.compile(r"\bGOCSPX-[0-9A-Za-z_-]{20,}")),
    ("secret: Google OAuth token", re.compile(r"\b(?:ya29\.[0-9A-Za-z._-]{30,}|1//0[0-9A-Za-z_-]{30,})")),
    ("secret: AWS access key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("secret: API key (sk-...)", re.compile(r"\bsk-(?:live_|test_)?[A-Za-z0-9_-]{20,}")),
    ("secret: GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("secret: Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("secret: private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("secret: service-account JSON", re.compile(r"\"type\"\s*:\s*\"service_account\"")),
    ("secret: bearer literal", re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/-]{25,}")),
]

SELF_EXEMPT = {"core/octo_guard.py", "core/octo-guard"}
TEXT_OK_BINARY = (".png", ".ico")
HEX_DIGEST_RX = re.compile(r"(?<![0-9a-fA-F])(?:[0-9a-f]{40}|[0-9a-f]{64})(?![0-9a-fA-F])")


def load_local_rules() -> list[tuple[str, re.Pattern[str]]]:
    rules: list[tuple[str, re.Pattern[str]]] = []
    lf = os.environ.get("OCTO_GUARD_FILE") or os.path.expanduser("~/.config/octo/guard-strings.txt")
    if os.path.isfile(lf):
        with open(lf, encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if s.startswith("w:"):
                    rules.append((f"your string '{s[2:]}' (word)", re.compile(r"\b" + re.escape(s[2:]) + r"\b", re.I)))
                else:
                    rules.append((f"your string '{s}'", re.compile(re.escape(s), re.I)))
    return rules


def _hex_digest_spans(line: str) -> list[tuple[int, int]]:
    return [m.span() for m in HEX_DIGEST_RX.finditer(line) if any(c in "abcdef" for c in m.group(0))]


def git(*args: str, cwd: str | None = None, text: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=text)


def scan_text(label: str, text: str, findings: list[str], local_rules: list[tuple[str, re.Pattern[str]]], *, self_file: bool = False) -> None:
    rules = local_rules if self_file else BUILTIN + local_rules
    for n, line in enumerate(text.splitlines(), 1):
        hex_spans = None
        for name, rx in rules:
            if name == "long number (project number?)":
                for m in rx.finditer(line):
                    if hex_spans is None:
                        hex_spans = _hex_digest_spans(line)
                    if any(s <= m.start() and m.end() <= e for s, e in hex_spans):
                        continue
                    findings.append(f"{label}:{n}: {name}: ...{line[max(0, m.start()-15):m.end()+15].strip()}...")
                    break
                continue
            m = rx.search(line)
            if m:
                snippet = f"<REDACTED len={len(m.group(0))}>" if name.startswith("secret:") else f"...{line[max(0, m.start()-15):m.end()+15].strip()}..."
                findings.append(f"{label}:{n}: {name}: {snippet}")


def scan_blob(label: str, rel_name: str, data: bytes, findings: list[str], local_rules: list[tuple[str, re.Pattern[str]]]) -> None:
    if b"\0" in data:
        if not rel_name.lower().endswith(TEXT_OK_BINARY):
            findings.append(f"{label}: binary file not allowed (only png/ico): {rel_name}")
        return
    scan_text(label, data.decode("utf-8", "replace"), findings, local_rules, self_file=rel_name in SELF_EXEMPT)


def is_counted_slim_file(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    if not norm.startswith(COUNTED_PREFIXES) or "/__pycache__/" in norm or norm.endswith(".pyc"):
        return False
    base = norm.rsplit("/", 1)[-1]
    return norm.endswith(COUNTED_EXTS) or ("." not in base and norm.startswith("core/"))


def check_loc_caps(
    files_with_lines: list[tuple[str, int]],
    *,
    max_file_lines: int = MAX_FILE_LINES,
    max_files: int = MAX_CORE_BOARD_FILES,
    max_total_lines: int = MAX_TOTAL_LINES,
) -> tuple[list[str], dict[str, int]]:
    """Enforce hard Principle 6 LOC/file limits on counted core/ and board/ code files."""
    findings: list[str] = []
    counted = [(p, n) for p, n in files_with_lines if is_counted_slim_file(p)]
    total = 0
    for rel, nlines in sorted(counted):
        total += nlines
        if nlines > max_file_lines:
            findings.append(f"LOC cap exceeded: {rel} has {nlines} lines (max {max_file_lines})")
    if len(counted) > max_files:
        findings.append(f"File count cap exceeded: {len(counted)} core/board code files (max {max_files})")
    if total > max_total_lines:
        findings.append(f"Total LOC cap exceeded: {total} lines across core/+board/ (max {max_total_lines})")
    return findings, {"files": len(counted), "total_lines": total}


def check_working_tree(repo_root: str | pathlib.Path = ".", *, check_history: bool = False) -> tuple[list[str], dict[str, int]]:
    root = pathlib.Path(repo_root).resolve()
    local_rules = load_local_rules()
    findings: list[str] = []
    lf = git("ls-files", "-co", "-z", "--exclude-standard", cwd=str(root), text=True)
    if lf.returncode != 0:
        return [f"git ls-files failed (rc={lf.returncode})"], {"files": 0, "total_lines": 0}
    files_with_lines: list[tuple[str, int]] = []
    for rel in filter(None, lf.stdout.split("\0")):
        scan_text(f"name {rel}", rel, findings, local_rules)
        full = root / rel
        if full.is_file():
            data = full.read_bytes()
            scan_blob(rel, rel, data, findings, local_rules)
            if is_counted_slim_file(rel):
                files_with_lines.append((rel, len(data.decode("utf-8", "replace").splitlines())))
    loc_findings, stats = check_loc_caps(files_with_lines)
    findings.extend(loc_findings)
    if check_history:
        seen: set[tuple[str, bool]] = set()
        revs = git("rev-list", "HEAD", "--tags", cwd=str(root), text=True).stdout.split()
        for c in revs:
            _scan_commit(c, findings, seen, local_rules, cwd=str(root))
    return findings, stats


def _scan_commit(c: str, findings: list[str], seen: set[tuple[str, bool]], local_rules: list[tuple[str, re.Pattern[str]]], *, cwd: str | None = None) -> None:
    tag = c[:8]
    scan_text(f"message {tag}", git("log", "-1", "--format=%B", c, cwd=cwd, text=True).stdout, findings, local_rules)
    scan_text(f"identity {tag}", git("log", "-1", "--format=%an <%ae>%n%cn <%ce>", c, cwd=cwd, text=True).stdout, findings, local_rules)
    lt = git("ls-tree", "-r", "-z", "--name-only", c, cwd=cwd, text=True)
    if lt.returncode != 0:
        findings.append(f"{tag}: git ls-tree failed (rc={lt.returncode})")
        return
    for f in filter(None, lt.stdout.split("\0")):
        scan_text(f"name {tag}", f, findings, local_rules)
        rp = git("rev-parse", f"{c}:{f}", cwd=cwd, text=True)
        blob = rp.stdout.strip()
        if rp.returncode != 0 or not blob:
            findings.append(f"{tag}:{f}: git rev-parse failed")
            continue
        key = (blob, f in SELF_EXEMPT)
        if key in seen:
            continue
        seen.add(key)
        scan_blob(f"{tag}:{f}", f, git("cat-file", "blob", blob, cwd=cwd).stdout, findings, local_rules)


def _pre_push(argv: list[str]) -> int:
    local_rules = load_local_rules()
    findings: list[str] = []
    seen: set[tuple[str, bool]] = set()
    rf = (os.environ.get("OCTO_GUARD_REMOTE") if os.environ.get("OCTO_TEST") == "1" else None) or os.path.expanduser("~/.config/octo/guard-remote.txt")
    try:
        allowed = [l.strip() for l in open(rf, encoding="utf-8") if l.strip() and not l.startswith("#")]
    except OSError:
        allowed = []
    idx = argv.index("--pre-push")
    rname = argv[idx + 1] if len(argv) > idx + 1 else ""
    url = argv[idx + 2] if len(argv) > idx + 2 else ""
    if len(allowed) != 1 or url != allowed[0]:
        findings.append(f"push to '{url}' refused by {rf}")
        return _report(findings, "remote", {"files": 0, "total_lines": 0})
    for line in sys.stdin:
        parts = line.split()
        if len(parts) < 4:
            continue
        lref, lsha, rref, rsha = parts[:4]
        if not (rref == "refs/heads/main" or re.fullmatch(r"refs/tags/v[0-9A-Za-z._-]+", rref)):
            findings.append(f"push of '{lref}' to '{rref}' refused")
            continue
        if lsha == ZERO:
            findings.append(f"deleting '{rref}' refused")
            continue
        rev_args = ["rev-list", f"{rsha}..{lsha}"] if (rsha and rsha != ZERO) else (["rev-list", lsha, "--not", f"--remotes={rname}"] if rname else ["rev-list", lsha])
        rev = git(*rev_args, text=True)
        if rev.returncode != 0:
            findings.append(f"git {' '.join(rev_args)} failed (rc={rev.returncode})")
            continue
        for c in rev.stdout.split():
            _scan_commit(c, findings, seen, local_rules)
    wt_findings, stats = check_working_tree(".", check_history=False)
    findings.extend(wt_findings)
    return _report(findings, "pre-push", stats)


def _report(findings: list[str], what: str, stats: dict[str, int]) -> int:
    if findings:
        print(f"octo-guard: {len(findings)} problem(s) found:", file=sys.stderr)
        for x in findings[:40]:
            print("  " + x, file=sys.stderr)
        if len(findings) > 40:
            print(f"  ... and {len(findings) - 40} more", file=sys.stderr)
        return 1
    print(f"octo-guard: ok ({what}; {stats['files']}/{MAX_CORE_BOARD_FILES} files, {stats['total_lines']}/{MAX_TOTAL_LINES} LOC)")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if "--pre-push" in args:
        return _pre_push(args)
    findings, stats = check_working_tree(".", check_history=("--history" in args))
    return _report(findings, "working tree + history" if "--history" in args else "working tree", stats)


if __name__ == "__main__":
    raise SystemExit(main())
