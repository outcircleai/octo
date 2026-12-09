"""Regression tests for honest KPI aggregation (`computeBizKpis`) in board.html."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

BOARD_CORE_JS = Path(__file__).resolve().parent.parent / "board" / "static" / "board-core.js"


def _extract_js_function(source: str, name: str) -> str:
    m = re.search(rf"^function {re.escape(name)}\s*\([^)]*\)\s*\{{", source, re.MULTILINE)
    if not m:
        raise AssertionError(f"Function {name} not found in board-core.js")
    end_m = re.search(r"^\}", source[m.end() :], re.MULTILINE)
    if not end_m:
        raise AssertionError(f"Unclosed top-level function {name}")
    return source[m.start() : m.end() + end_m.end()]


def _find_node() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    nvm_nodes = sorted(Path.home().glob(".nvm/versions/node/*/bin/node"), reverse=True)
    return str(nvm_nodes[0]) if nvm_nodes else None


class TestBoardBizKpis(unittest.TestCase):
    def test_compute_biz_kpis_honesty_and_month_rollover(self) -> None:
        node = _find_node()
        self.assertIsNotNone(node, "node binary not found")
        html = BOARD_CORE_JS.read_text(encoding="utf-8")
        fn = _extract_js_function(html, "computeBizKpis")

        t_de = {
            "rev": "Umsatz (Monat)",
            "revPrev": "Vorm.",
            "noData": "Keine Daten",
            "replies": "Gespräch / Mo",
            "repliesPl": "Gespräche / Mo",
        }
        cases = {
            "month_rollover": [
                {
                    "name": "ProdA",
                    "zahlen": [
                        {"key": "conversations", "zeitraum": "this month", "wert": 0, "stand": "2026-12-02T15:00:00Z"},
                        {"key": "revenue", "zeitraum": "this month", "wert": 0.0, "wert_vormonat": 18.47, "stand": "2026-12-02T06:06:06Z"},
                    ],
                },
                {
                    "name": "ProdB",
                    "zahlen": [
                        {"key": "conversations", "zeitraum": "since 14 Oct", "wert": 99},
                        {"key": "revenue", "zeitraum": "this month", "wert": 0.0, "wert_vormonat": 0.0},
                    ],
                },
            ],
            "missing_sources": [
                {
                    "name": "ProdA",
                    "zahlen": [
                        {"key": "conversations", "zeitraum": "this month", "wert": None, "grund": "no figure: file missing"},
                        {"key": "revenue", "zeitraum": "this month", "wert": None, "grund": "no figure: file missing"},
                    ],
                }
            ],
            "multi_product_sum_and_singular": [
                {
                    "name": "ProdA",
                    "zahlen": [
                        {"key": "conversations", "zeitraum": "this month", "wert": 1},
                        {"key": "revenue", "zeitraum": "this month", "wert": 10.5, "wert_vormonat": 5.0},
                    ],
                },
                {
                    "name": "ProdB",
                    "zahlen": [
                        {"key": "revenue", "zeitraum": "this month", "wert": 2.25, "wert_vormonat": 1.5},
                    ],
                },
            ],
        }

        script = f"""
{fn}
const t = {json.dumps(t_de)};
const cases = {json.dumps(cases)};
const out = {{}};
for (const [k, v] of Object.entries(cases)) out[k] = computeBizKpis(v, t);
console.log(JSON.stringify(out));
"""
        proc = subprocess.run([node, "-e", script], text=True, capture_output=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)

        # Month rollover: €0,00 MTD with previous month context, and monthly replies ignores all-time 99
        r1 = res["month_rollover"]
        self.assertEqual(r1["rev"], "€0,00")
        self.assertEqual(r1["revSub"], "Umsatz (Monat) · Vorm. €18,47")
        self.assertEqual(r1["replies"], "0")
        self.assertEqual(r1["repLabel"], "Gespräche / Mo")

        # Missing sources: NEVER fake €0,00 or 0 — show honest em-dash and error reason in tooltip
        r2 = res["missing_sources"]
        self.assertEqual(r2["rev"], "—")
        self.assertEqual(r2["replies"], "—")
        self.assertIn("file missing", r2["revTitle"])
        self.assertIn("file missing", r2["repTitle"])

        # Multi-product sum and singular reply label
        r3 = res["multi_product_sum_and_singular"]
        self.assertEqual(r3["rev"], "€12,75")
        self.assertEqual(r3["revSub"], "Umsatz (Monat) · Vorm. €6,50")
        self.assertEqual(r3["replies"], "1")
        self.assertEqual(r3["repLabel"], "Gespräch / Mo")


if __name__ == "__main__":
    unittest.main()
