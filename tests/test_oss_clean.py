"""Automated OSS-Cleanliness gate for Octo Core.

Ensures zero private company/owner/customer identifiers ever leak into
the open-source Octo Core (`board/app.py`, `board/static/*.html`, `core/octo-*`).
Reads instance-specific blocklist from `~/.config/octo/guard-strings.txt` (kept outside the repo).
"""
import os
import pathlib
import re
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
BUILTIN_RULES = [
    ("absolute home path", re.compile(r"/home/(?!you\b)[a-z][a-z0-9_-]*")),
    ("owner projects path", re.compile(r"~/" + "projects")),
]


def _load_local_rules() -> list[tuple[str, re.Pattern]]:
    rules = list(BUILTIN_RULES)
    lf = os.environ.get("OCTO_GUARD_FILE") or os.path.expanduser("~/.config/octo/guard-strings.txt")
    if os.path.isfile(lf):
        with open(lf, encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if s.startswith("w:"):
                    rules.append((f"guard word '{s[2:]}'", re.compile(r"\b" + re.escape(s[2:]) + r"\b", re.I)))
                else:
                    rules.append((f"guard string '{s}'", re.compile(re.escape(s), re.I)))
    return rules


class TestOssClean(unittest.TestCase):
    def test_zero_private_leaks_in_core(self):
        import subprocess
        rules = _load_local_rules()
        tracked = subprocess.check_output(
            ["git", "-C", str(REPO), "ls-files", "board/", "core/", "modules/", "config/"],
            text=True,
        ).splitlines()
        targets = [
            REPO / f for f in tracked
            if f not in ("core/octo-guard",)
            and not f.endswith((".png", ".ico", ".zip", ".webmanifest"))
            and (REPO / f).is_file()
        ]
        self.assertGreaterEqual(len(targets), 15, "Expected core scripts to be present in repo")
        leaks = []
        for path in targets:
            txt = path.read_text(encoding="utf-8")
            for lineno, line in enumerate(txt.splitlines(), 1):
                for label, rx in rules:
                    m = rx.search(line)
                    if m:
                        leaks.append(f"{path.relative_to(REPO)}:{lineno}: {label}: {m.group(0)!r}")
        self.assertEqual(leaks, [], "Private references leaked into OSS Core:\n" + "\n".join(leaks))

    def test_no_fake_connectors_or_dead_links(self):
        forbidden = [
            "/review/20112026",
            "141 Alt-Schnipsel",
            "octo-stripe",
            "AI Ultra",
            "UStVA",
            "Stimme für Maya",
            "ELSTER",
            "In Buffer:",
            "sales-outreach",
            "linkedin-content",
            "legal-finance",
            "support-tickets",
            "mail-routing",
        ]
        targets = [
            REPO / "board/app.py",
            REPO / "config/octo.example.json",
            *sorted(p for p in (REPO / "board/static").glob("*.html") if p.name != "index.html"),
            *sorted(p for p in (REPO / "board/static").glob("*.css")),
            *sorted(p for p in (REPO / "board/static").glob("*.js") if p.name != "mermaid.min.js"),
            *sorted(p for p in (REPO / "core").glob("octo-*") if p.name != "octo-guard"),
        ]
        hits = []
        for p in targets:
            txt = p.read_text(encoding="utf-8")
            for needle in forbidden:
                if needle in txt:
                    hits.append(f"{p.relative_to(REPO)}: forbidden hardcoded topic/artifact {needle!r}")
        self.assertEqual(hits, [], "Fake/hardcoded B2B artifacts found in OSS Core:\n" + "\n".join(hits))

    def test_zero_legacy_filenames(self):
        """Ensure no legacy German or version-suffixed filenames exist in the OSS repo."""
        import subprocess
        out = subprocess.check_output(["git", "-C", str(REPO), "ls-files"], text=True)
        bad_patterns = re.compile(
            r"(^|/)(tafel|aktion|freigabe_grant|ja_grant|karte_grant|architektur|v2\.html|core_v3)(\.|$)",
            re.I,
        )
        bad = [f for f in out.splitlines() if bad_patterns.search(f)]
        self.assertEqual(bad, [], "Legacy/German/versioned filenames found in OSS repo:\n" + "\n".join(bad))

    def test_octo_guard_hex_digest_exemption_keeps_long_numbers_blocked(self):
        """SHA-1/SHA-256 hex digests starting with 11+ digits must not false-positive,
        while real long numbers (alone, all-digit 40-char, or on the same line as a hash) still fail."""
        import importlib.machinery
        import importlib.util

        guard_path = str(REPO / "core/octo-guard")
        loader = importlib.machinery.SourceFileLoader("octo_guard_mod", guard_path)
        spec = importlib.util.spec_from_loader("octo_guard_mod", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        mod.LOCAL = []

        sha256 = "76926672" + "504946" + "c0ec7e8bc1d4ca4c428792bf9790bcbce3331f907f3410cf34"
        sha1 = "123456" + "789012" + "abcdef1234567890abcdef123456"
        proj_num = "123456" + "789012"
        all_digits_40 = ("98765" + "43210") * 4

        # 1. Pure SHA-256 and SHA-1 digests: 0 findings
        f_ok: list[str] = []
        mod.scan("sample.sh", f"{sha256}  contracts/auftrag.schema.json\ncommit {sha1}\n", f_ok)
        self.assertEqual(f_ok, [])

        # 2. Standalone 12-digit project number: must flag
        f_num: list[str] = []
        mod.scan("cfg.json", f'project_number = "{proj_num}"\n', f_num)
        self.assertEqual(len(f_num), 1)
        self.assertIn("long number", f_num[0])

        # 3. SHA-256 AND real project number on the SAME line: must still flag the project number
        f_both: list[str] = []
        mod.scan("mixed.txt", f"{sha256} project={proj_num}\n", f_both)
        self.assertEqual(len(f_both), 1)
        self.assertIn("long number", f_both[0])

        # 4. 40-char all-digit string (no a-f hex letters): must still flag
        f_all_digits: list[str] = []
        mod.scan("digits.txt", f"id={all_digits_40}\n", f_all_digits)
        self.assertEqual(len(f_all_digits), 1)
        self.assertIn("long number", f_all_digits[0])


if __name__ == "__main__":
    unittest.main()
