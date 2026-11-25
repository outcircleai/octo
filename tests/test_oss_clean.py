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
        rules = _load_local_rules()
        targets = [
            REPO / "board/app.py",
            REPO / "board/mod_meeting.py",
            REPO / "board/static/stt.js",
            REPO / "config/octo.example.json",
            *sorted(
                p for p in (REPO / "board/static").glob("*.html")
                if p.name != "index.html"
            ),
            *sorted(
                p for p in (REPO / "core").glob("octo-*")
                if p.name != "octo-guard"
            ),
            *sorted((REPO / "modules/meeting").glob("*.py")),
        ]
        self.assertGreaterEqual(len(targets), 7, "Expected core scripts to be present in repo")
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


if __name__ == "__main__":
    unittest.main()
