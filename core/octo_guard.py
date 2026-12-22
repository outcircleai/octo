#!/usr/bin/env python3
"""octo_guard.py: OSS neutrality/secret scanner + mechanical architecture, complexity & anti-bloat guard.

Usage:
  python3 core/octo_guard.py [--history]
  python3 core/octo_guard.py --pre-push <remote> <url>

Mechanical Slim & Structure Guards (ARCHITECTURE.md Principle 6):
  1. Stdlib-Only Firewall (AST): core/ & board/ Python code imports only Python stdlib + declared repo modules
  2. Acyclic Layer Firewall (AST): 0 circular imports, every .py declared in MODULE_LAYERS, strict L0->L1->L2->L3 & L4 UI isolation
  3. Anti-Bloat Guard: <= 1,000 LOC/file (hard), advisory warnings above 26 core+board files or 10,000 total LOC
  4. Anti-God-Function (AST): <= 30 cyclomatic complexity (hard), advisory warning above 80 LOC per Python function
  5. Anti-Code-Golf (Tokenizer): 0 semicolon statement chains (`a(); b()`) in Python code
  6. Syntax Interlock: Python AST parse, `bash -n` on shell scripts/hooks, `node --check` on JS (when node is installed)
  7. Secrets & OSS Neutrality: PII/home-path/secret regexes, binary blocklist, strict pre-push remote guard
"""
from __future__ import annotations

import ast
import io
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tokenize

ZERO = "0" * 40
MAX_FILE_LINES = 1000
MAX_GOAL_LINES = 150
MAX_CORE_BOARD_FILES = 26
MAX_TOTAL_LINES = 10000
MAX_FUNC_LINES = 80
MAX_FUNC_COMPLEXITY = 30
WORKSPACE_DIRS = ("goals", "skills", "apps")
WORKSPACE_SKIP_DIRS = frozenset({"__pycache__", ".git", "runs", "data", "node_modules", ".venv", "venv"})
COUNTED_PREFIXES = ("core/", "board/")
COUNTED_EXTS = (".py", ".js", ".html", ".css", ".webmanifest", ".sh")

MODULE_LAYERS: dict[str, str] = {
    "core/octo_store.py": "L0",
    "core/octo_policy.py": "L0",
    "core/octo_guard.py": "L0",
    "core/octo_agy.py": "L1",
    "core/octo_mcp.py": "L1",
    "core/octo_actions.py": "L2",
    "core/octo_goals.py": "L2",
    "core/octo_chat.py": "L2",
    "core/octo_preflight.py": "L2",
    "core/octo_update.py": "L2",
    "core/octo_worker.py": "L3",
    "core/octo_setup.py": "L3",
    "core/octo_verify.py": "L3",
    "board/http_utils.py": "L4",
    "board/mcp_connect.py": "L4",
    "board/store.py": "L4",
    "board/app.py": "L4",
}
LAYER_ALLOWED_DEPS: dict[str, frozenset[str]] = {
    "L0": frozenset(),
    "L1": frozenset({"L0"}),
    "L2": frozenset({"L0", "L1"}),
    "L3": frozenset({"L0", "L1", "L2"}),
    "L4": frozenset({"L0", "L4"}),
}
L4_EXTRA_ALLOWED_TARGETS = frozenset({"core/octo_goals.py"})
OPTIONAL_LAZY_IMPORTS: dict[str, frozenset[str]] = {
    "board/store.py": frozenset({"pywebpush"}),
}
STDLIB_MODULES = frozenset(getattr(sys, "stdlib_module_names", ())) | frozenset(sys.builtin_module_names)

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
SECRET_RULES = [r for r in BUILTIN if r[0].startswith("secret:")]
SKILL_PATH_RX = re.compile(r'''(?:skills[/\\]([a-z0-9][a-z0-9_-]*)|["']skills["']\s*(?:/|,)\s*["']([a-z0-9][a-z0-9_-]*)["'])''')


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


def scan_text(
    label: str,
    text: str,
    findings: list[str],
    local_rules: list[tuple[str, re.Pattern[str]]],
    *,
    self_file: bool = False,
) -> None:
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
                    findings.append(f"{label}:{n}: {name}: ...{line[max(0, m.start() - 15):m.end() + 15].strip()}...")
                    break
                continue
            m = rx.search(line)
            if m:
                snippet = f"<REDACTED len={len(m.group(0))}>" if name.startswith("secret:") else f"...{line[max(0, m.start() - 15):m.end() + 15].strip()}..."
                findings.append(f"{label}:{n}: {name}: {snippet}")


def scan_blob(
    label: str,
    rel_name: str,
    data: bytes,
    findings: list[str],
    local_rules: list[tuple[str, re.Pattern[str]]],
) -> None:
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
) -> tuple[list[str], dict[str, object]]:
    """Enforce hard per-file LOC cap and emit non-blocking warnings for total file/LOC budgets."""
    findings: list[str] = []
    warnings: list[str] = []
    counted = [(p, n) for p, n in files_with_lines if is_counted_slim_file(p)]
    total = 0
    for rel, nlines in sorted(counted):
        total += nlines
        if nlines > max_file_lines:
            findings.append(f"LOC cap exceeded: {rel} has {nlines} lines (max {max_file_lines})")
    if len(counted) > max_files:
        warnings.append(f"File count advisory: {len(counted)} core/board code files (soft target {max_files})")
    if total > max_total_lines:
        warnings.append(f"Total LOC advisory: {total} lines across core/+board/ (soft target {max_total_lines})")
    return findings, {"files": len(counted), "total_lines": total, "warnings": warnings}


def _own_cyclomatic_complexity(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    branches = 0
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp)):
            branches += 1
        elif isinstance(node, ast.BoolOp):
            branches += len(node.values) - 1
        stack.extend(ast.iter_child_nodes(node))
    return 1 + branches


def _extract_import_roots(tree: ast.AST) -> list[tuple[int, str, str, bool]]:
    out: list[tuple[int, str, str, bool]] = []

    def _visit(node: ast.AST, in_func: bool) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.append((node.lineno, alias.name, alias.name.split(".")[0], in_func))
            return
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0:
                dots = "." * node.level
                if mod:
                    out.append((node.lineno, f"{dots}{mod}", mod.split(".")[0], in_func))
                else:
                    for alias in node.names:
                        out.append((node.lineno, f"{dots}{alias.name}", alias.name.split(".")[0], in_func))
            elif mod:
                out.append((node.lineno, mod, mod.split(".")[0], in_func))
            return
        next_in_func = in_func or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for child in ast.iter_child_nodes(node):
            _visit(child, next_in_func)

    _visit(tree, False)
    return out


def _resolve_internal_target(src_rel: str, full_mod: str, root_mod: str, known_by_stem: dict[str, list[str]]) -> str | None:
    if full_mod in ("core", "board") or root_mod in ("core", "board"):
        parts = full_mod.split(".")
        if len(parts) >= 2:
            cand = f"{parts[0]}/{parts[1]}.py"
            if cand in {p for ps in known_by_stem.values() for p in ps}:
                return cand
    cands = known_by_stem.get(root_mod) or []
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    src_dir = src_rel.split("/", 1)[0]
    for cand in cands:
        if cand.startswith(src_dir + "/"):
            return cand
    return cands[0]


def _check_semicolons(rel: str, src: str) -> list[str]:
    findings: list[str] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.OP and tok.string == ";":
                findings.append(f"Code-golf semicolon forbidden: {rel}:{tok.start[0]}")
    except tokenize.TokenError as exc:
        findings.append(f"Python tokenize error in {rel}: {exc}")
    return findings


def _check_func_limits(
    rel: str,
    tree: ast.AST,
    *,
    max_func_lines: int,
    max_func_cc: int,
    warnings: list[str] | None = None,
) -> list[str]:
    findings: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        flen = (node.end_lineno or node.lineno) - node.lineno + 1
        cc = _own_cyclomatic_complexity(node)
        if flen > max_func_lines and warnings is not None:
            warnings.append(f"Function length advisory: {rel}:{node.lineno} {node.name}() has {flen} LOC (soft target {max_func_lines})")
        if cc > max_func_cc:
            findings.append(f"Function too complex: {rel}:{node.lineno} {node.name}() has CC={cc} (max {max_func_cc})")
    return findings


def _find_import_cycles(graph: dict[str, set[str]]) -> list[str]:
    state: dict[str, int] = {}
    path: list[str] = []
    cycles: list[str] = []
    seen_sigs: set[tuple[str, ...]] = set()

    def _dfs(node: str) -> None:
        state[node] = 1
        path.append(node)
        for nxt in sorted(graph.get(node, set())):
            st = state.get(nxt, 0)
            if st == 1:
                idx = path.index(nxt)
                cyc = path[idx:] + [nxt]
                sig = tuple(sorted(set(cyc[:-1])))
                if sig not in seen_sigs:
                    seen_sigs.add(sig)
                    cycles.append(f"Circular import forbidden: {' -> '.join(cyc)}")
            elif st == 0 and nxt in graph:
                _dfs(nxt)
        path.pop()
        state[node] = 2

    for start in sorted(graph):
        if state.get(start, 0) == 0:
            _dfs(start)
    return cycles


def check_architecture_sources(
    py_sources: dict[str, str],
    *,
    module_layers: dict[str, str] | None = None,
    max_func_lines: int = MAX_FUNC_LINES,
    max_func_cc: int = MAX_FUNC_COMPLEXITY,
    warnings: list[str] | None = None,
) -> list[str]:
    """Enforce stdlib-only imports, acyclic layer boundaries, function complexity & anti-code-golf."""
    layers = MODULE_LAYERS if module_layers is None else module_layers
    findings: list[str] = []
    known_by_stem: dict[str, list[str]] = {}
    for rel in sorted(py_sources):
        stem = pathlib.Path(rel).stem
        known_by_stem.setdefault(stem, []).append(rel)

    graph: dict[str, set[str]] = {rel: set() for rel in py_sources}
    for rel, src in sorted(py_sources.items()):
        if rel not in layers:
            findings.append(f"Undeclared module layer (add to MODULE_LAYERS): {rel}")
        findings.extend(_check_semicolons(rel, src))
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            findings.append(f"Python syntax error: {rel}:{exc.lineno}: {exc.msg}")
            continue
        findings.extend(_check_func_limits(rel, tree, max_func_lines=max_func_lines, max_func_cc=max_func_cc, warnings=warnings))
        src_layer = layers.get(rel)
        for lineno, full_mod, root_mod, in_func in _extract_import_roots(tree):
            if not root_mod:
                continue
            target = _resolve_internal_target(rel, full_mod, root_mod, known_by_stem)
            if target is not None:
                if target != rel:
                    graph[rel].add(target)
                    _check_layer_edge(rel, src_layer, target, layers.get(target), lineno, findings)
            elif full_mod.startswith("."):
                findings.append(f"Unresolved relative import forbidden: {rel}:{lineno} imports '{full_mod}'")
            elif root_mod not in STDLIB_MODULES:
                if not (in_func and root_mod in OPTIONAL_LAZY_IMPORTS.get(rel, frozenset())):
                    findings.append(f"Non-stdlib import forbidden (zero-pip guarantee): {rel}:{lineno} imports '{full_mod}'")
    findings.extend(_find_import_cycles(graph))
    return findings


def _check_layer_edge(
    src: str,
    src_layer: str | None,
    target: str,
    tgt_layer: str | None,
    lineno: int,
    findings: list[str],
) -> None:
    if not src_layer or not tgt_layer:
        return
    if src_layer == "L4" and target in L4_EXTRA_ALLOWED_TARGETS:
        return
    allowed = LAYER_ALLOWED_DEPS.get(src_layer, frozenset())
    if tgt_layer not in allowed:
        findings.append(f"Layer violation: {src}:{lineno} ({src_layer}) cannot import {target} ({tgt_layer})")


def check_script_syntax(root: pathlib.Path, rel_paths: list[str], *, any_js: bool = False) -> list[str]:
    """Run `bash -n` on shell scripts/hooks and `node --check` on JS when runtimes are available."""
    findings: list[str] = []
    bash_bin = shutil.which("bash")
    node_bin = shutil.which("node")
    for rel in sorted(rel_paths):
        full = root / rel
        if not full.is_file():
            continue
        if bash_bin and (rel.endswith(".sh") or rel.startswith(".githooks/")):
            res = subprocess.run([bash_bin, "-n", str(full)], capture_output=True, text=True)
            if res.returncode != 0:
                findings.append(f"Shell syntax error in {rel}: {(res.stderr or res.stdout).strip()[:160]}")
        elif node_bin and rel.endswith(".js") and (any_js or rel.startswith("board/static/")):
            res = subprocess.run([node_bin, "--check", str(full)], capture_output=True, text=True)
            if res.returncode != 0:
                findings.append(f"JS syntax error in {rel}: {(res.stderr or res.stdout).strip()[:160]}")
    return findings


def check_working_tree(repo_root: str | pathlib.Path = ".", *, check_history: bool = False) -> tuple[list[str], dict[str, object]]:
    root = pathlib.Path(repo_root).resolve()
    local_rules = load_local_rules()
    findings: list[str] = []
    lf = git("ls-files", "-co", "-z", "--exclude-standard", cwd=str(root), text=True)
    if lf.returncode != 0:
        return [f"git ls-files failed (rc={lf.returncode})"], {"files": 0, "total_lines": 0}
    files_with_lines: list[tuple[str, int]] = []
    py_sources: dict[str, str] = {}
    all_rels: list[str] = []
    for rel in filter(None, lf.stdout.split("\0")):
        all_rels.append(rel)
        scan_text(f"name {rel}", rel, findings, local_rules)
        full = root / rel
        if full.is_file():
            data = full.read_bytes()
            scan_blob(rel, rel, data, findings, local_rules)
            if is_counted_slim_file(rel):
                txt = data.decode("utf-8", "replace")
                files_with_lines.append((rel, len(txt.splitlines())))
                if rel.endswith(".py"):
                    py_sources[rel] = txt
    loc_findings, stats = check_loc_caps(files_with_lines)
    findings.extend(loc_findings)
    arch_warnings: list[str] = list(stats.get("warnings") or [])
    findings.extend(check_architecture_sources(py_sources, warnings=arch_warnings))
    stats["warnings"] = arch_warnings
    findings.extend(check_script_syntax(root, all_rels))
    if check_history:
        seen: set[tuple[str, bool]] = set()
        revs = git("rev-list", "HEAD", "--tags", cwd=str(root), text=True).stdout.split()
        for c in revs:
            _scan_commit(c, findings, seen, local_rules, cwd=str(root))
    return findings, stats


def _scan_commit(
    c: str,
    findings: list[str],
    seen: set[tuple[str, bool]],
    local_rules: list[tuple[str, re.Pattern[str]]],
    *,
    cwd: str | None = None,
) -> None:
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


def _load_skill_deps(ws_root: pathlib.Path) -> tuple[dict[str, set[str]], list[str]]:
    import json

    deps: dict[str, set[str]] = {}
    findings: list[str] = []
    skills_dir = ws_root / "skills"
    if not skills_dir.is_dir():
        return deps, findings
    for child in sorted(skills_dir.iterdir()):
        if not child.is_dir() or child.name.startswith(".") or child.name in WORKSPACE_SKIP_DIRS:
            continue
        deps[child.name] = set()
        meta_path = child / "skill.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception as exc:
            findings.append(f"Invalid JSON in skills/{child.name}/skill.json: {exc}")
            continue
        raw_deps = meta.get("depends_on") if isinstance(meta, dict) else None
        if raw_deps is not None:
            if not isinstance(raw_deps, list) or not all(isinstance(x, str) and x.strip() for x in raw_deps):
                findings.append(f"Invalid depends_on in skills/{child.name}/skill.json (expected list[str])")
            else:
                deps[child.name] = {x.strip() for x in raw_deps}
    return deps, findings


def _check_workspace_py(
    rel: str,
    txt: str,
    *,
    all_skills: set[str],
    skill_deps: dict[str, set[str]],
) -> list[str]:
    findings: list[str] = []
    try:
        tree = ast.parse(txt, filename=rel)
    except SyntaxError as exc:
        return [f"Python syntax error in {rel}:{exc.lineno}: {exc.msg}"]
    is_test = "/tests/" in rel or rel.endswith("_test.py") or pathlib.Path(rel).name.startswith("test_")
    if rel.startswith("goals/") and not is_test:
        nlines = len(txt.splitlines())
        if nlines > MAX_GOAL_LINES:
            findings.append(f"Goal LOC cap exceeded: {rel} has {nlines} lines (max {MAX_GOAL_LINES})")
        for lineno, full_mod, root_mod, _ in _extract_import_roots(tree):
            if root_mod == "sqlite3":
                findings.append(f"Goal direct sqlite3 import forbidden (delegate to skill): {rel}:{lineno} ({full_mod})")
    if rel.startswith("skills/") and not is_test:
        own = rel.split("/", 2)[1]
        declared = skill_deps.get(own, set())
        for lineno, full_mod, root_mod, _ in _extract_import_roots(tree):
            if root_mod == "skills":
                findings.append(f"Cross-skill direct import forbidden: {rel}:{lineno} imports {full_mod!r}")
        for lineno, line in enumerate(txt.splitlines(), 1):
            for match in SKILL_PATH_RX.finditer(line):
                other = match.group(1) or match.group(2)
                if other and other != own and other in all_skills and other not in declared:
                    findings.append(
                        f"Undeclared cross-skill reference: {rel}:{lineno} references skill {other!r} "
                        f"(declare in skills/{own}/skill.json depends_on)"
                    )
    return findings


def _walk_workspace_files(ws_root: pathlib.Path) -> list[str]:
    rels: list[str] = []
    for top in WORKSPACE_DIRS:
        base = ws_root / top
        if not base.is_dir():
            continue
        for cur, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in WORKSPACE_SKIP_DIRS and not d.startswith("."))
            for fname in sorted(files):
                full = pathlib.Path(cur) / fname
                if full.is_symlink() or not full.is_file():
                    continue
                rels.append(full.relative_to(ws_root).as_posix())
    return rels


def _scan_secrets_only(label: str, text: str, findings: list[str]) -> None:
    for n, line in enumerate(text.splitlines(), 1):
        for name, rx in SECRET_RULES:
            m = rx.search(line)
            if m:
                findings.append(f"{label}:{n}: {name}: <REDACTED len={len(m.group(0))}>")


def check_workspace_tree(workspace_root: str | pathlib.Path) -> tuple[list[str], dict[str, object]]:
    root = pathlib.Path(workspace_root).expanduser().resolve()
    if not root.is_dir():
        return [f"Workspace directory not found: {root}"], {"files": 0, "total_lines": 0}
    skill_deps, findings = _load_skill_deps(root)
    all_skills = set(skill_deps.keys())
    for sk, targets in sorted(skill_deps.items()):
        for tgt in sorted(targets):
            if tgt not in all_skills:
                findings.append(f"Unknown skill in skills/{sk}/skill.json depends_on: {tgt!r}")
    findings.extend(_find_import_cycles(skill_deps))
    rels = _walk_workspace_files(root)
    total_lines = 0
    code_files = 0
    for rel in rels:
        data = (root / rel).read_bytes()
        if b"\x00" in data:
            continue
        txt = data.decode("utf-8", "replace")
        _scan_secrets_only(rel, txt, findings)
        if rel.endswith(COUNTED_EXTS):
            nlines = len(txt.splitlines())
            code_files += 1
            total_lines += nlines
            if nlines > MAX_FILE_LINES:
                findings.append(f"LOC cap exceeded: {rel} has {nlines} lines (max {MAX_FILE_LINES})")
        if rel.endswith(".py"):
            findings.extend(_check_workspace_py(rel, txt, all_skills=all_skills, skill_deps=skill_deps))
    findings.extend(check_script_syntax(root, rels, any_js=True))
    return findings, {"files": code_files, "total_lines": total_lines, "skills": len(all_skills), "profile": "workspace"}


def _report(findings: list[str], what: str, stats: dict[str, object]) -> int:
    if findings:
        print(f"octo-guard: {len(findings)} problem(s) found:", file=sys.stderr)
        for x in findings[:40]:
            print("  " + x, file=sys.stderr)
        if len(findings) > 40:
            print(f"  ... and {len(findings) - 40} more", file=sys.stderr)
        return 1
    for w in stats.get("warnings") or []:
        print(f"octo-guard: warning: {w}", file=sys.stderr)
    if stats.get("profile") == "workspace":
        print(f"octo-guard: ok ({what}; {stats['files']} code files, {stats['total_lines']} LOC, {stats.get('skills', 0)} skills)")
        return 0
    print(f"octo-guard: ok ({what}; {stats['files']}/{MAX_CORE_BOARD_FILES} files, {stats['total_lines']}/{MAX_TOTAL_LINES} LOC)")
    return 0


def _parse_profile_args(args: list[str]) -> tuple[str, str]:
    profile = "core"
    target = ""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--profile" and i + 1 < len(args):
            profile = args[i + 1].strip().lower()
            i += 2
        elif a.startswith("--profile="):
            profile = a.split("=", 1)[1].strip().lower()
            i += 1
        elif not a.startswith("-"):
            target = a
            i += 1
        else:
            i += 1
    return profile, target


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if "--pre-push" in args:
        return _pre_push(args)
    profile, target = _parse_profile_args(args)
    if profile == "workspace":
        ws = target or os.environ.get("OCTO_WORKSPACE") or os.path.expanduser("~/octo-workspace")
        findings, stats = check_workspace_tree(ws)
        return _report(findings, f"workspace {ws}", stats)
    if profile != "core":
        print(f"octo-guard: unknown profile {profile!r} (expected core or workspace)", file=sys.stderr)
        return 2
    findings, stats = check_working_tree(".", check_history=("--history" in args))
    return _report(findings, "working tree + history" if "--history" in args else "working tree", stats)


if __name__ == "__main__":
    raise SystemExit(main())
