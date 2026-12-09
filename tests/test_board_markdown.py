"""Tests for universal Markdown rendering (`renderChatMd`) across Octo Board cards and chat."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

BOARD_STATIC = Path(__file__).resolve().parent.parent / "board" / "static"
BOARD_HTML = BOARD_STATIC / "board.html"
BOARD_CSS = BOARD_STATIC / "board.css"
BOARD_CORE_JS = BOARD_STATIC / "board-core.js"
BOARD_CHAT_JS = BOARD_STATIC / "board-chat.js"


def _extract_js_function(source: str, name: str) -> str:
    m = re.search(rf"^function {re.escape(name)}\s*\([^)]*\)\s*\{{", source, re.MULTILINE)
    if not m:
        raise AssertionError(f"Function {name} not found in board.html")
    # Single-line function (e.g. function esc(s){...})
    line_end = source.find("\n", m.start())
    line = source[m.start() : line_end if line_end != -1 else len(source)]
    if line.rstrip().endswith("}"):
        return line
    # Multi-line top-level function ends at a line starting with "}"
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


class TestBoardUniversalMarkdown(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = "\n".join(
            p.read_text(encoding="utf-8")
            for p in (BOARD_HTML, BOARD_CSS, BOARD_CORE_JS, BOARD_CHAT_JS)
        )
        cls.core_js = BOARD_CORE_JS.read_text(encoding="utf-8")
        cls.chat_js = BOARD_CHAT_JS.read_text(encoding="utf-8")

    def test_all_card_types_use_render_chat_md(self) -> None:
        # Type 1 (mail-triage summaryLine)
        self.assertIn('class="chat-md card-md">${renderChatMd(summaryLine)}', self.html)
        # Type 2 (editable draft context text)
        self.assertIn('class="chat-md card-md-muted">${renderChatMd(txt)}', self.html)
        # Type 3 (decision / alarm vorschlag & preview-box)
        self.assertIn('class="chat-md card-md-vorschlag">${renderChatMd(vorschlag)}', self.html)
        self.assertIn('class="preview-box chat-md">${renderChatMd(txt)}', self.html)
        # Chat card-suggestion preview
        self.assertIn('renderChatMd((m.card_suggestion.text||"").slice(0,320))', self.html)
        # No card body still falls back to plain linkify(txt)
        self.assertNotIn("${linkify(txt)}", self.html)
        # CSS override prevents preview-box white-space:pre-wrap from breaking Markdown layout
        self.assertIn(".preview-box.chat-md{white-space:normal", self.html)

    def test_js_syntax_and_render_chat_md_behavior(self) -> None:
        node = _find_node()
        self.assertIsNotNone(node, "node binary not found in PATH or ~/.nvm")

        # 1) Full JS syntax check across split board scripts (board-core.js + board-chat.js)
        for js_path in (BOARD_CORE_JS, BOARD_CHAT_JS):
            chk = subprocess.run(
                [node, "--check", str(js_path)],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(chk.returncode, 0, f"{js_path.name} JS syntax error:\n{chk.stderr}")

        # 2) Behavioral & XSS tests against real esc() + renderChatMd()
        esc_fn = _extract_js_function(self.core_js, "esc")
        md_fn = _extract_js_function(self.chat_js, "renderChatMd")

        cases = {
            "xss_script": "<script>alert(1)</script> **bold**",
            "xss_js_link": "[click](javascript:alert(1)) and ![x](javascript:alert(1))",
            "xss_svg_data": "![svg](data:image/svg+xml;base64,PHN2Zz4=)",
            "inline_code_url": "Run `curl https://example.com/a*b*c` now.",
            "bare_url_punct": "See https://example.com/test.",
            "bare_url_entity": 'See https://example.com/?q="hi".',
            "table_with_code_pipe": "| Col | Val |\n|---|---:|\n| `a | b` | **42** |",
            "heading_and_body": "## Title\nBody line",
            "unicode_bullets": "• First item\n• Second item",
            "fenced_code": "Before\n\n```text\nHello <world>\n```\n\nAfter",
            "safe_img": "![chart](/api/blob/chart.png)",
            "img_query_amp": "![pic](https://example.com/a.png?w=800&copy=1)",
            "placeholder_img_collision": "![@@BLOCK0@@](https://example.com/a.png)\n\n```js\nx\n```",
            "placeholder_inline_collision": "See @@BLOCK0@@ and `inline`",
            "img_backtick_url": "![a](https://example.com/`x`.png)",
        }

        harness = (
            "const curLang = 'de';\n"
            + esc_fn
            + "\n"
            + md_fn
            + "\n"
            + f"const cases = {json.dumps(cases)};\n"
            + "const out = {};\n"
            + "for (const [k, v] of Object.entries(cases)) out[k] = renderChatMd(v);\n"
            + "process.stdout.write(JSON.stringify(out));\n"
        )
        res = subprocess.run([node, "-e", harness], text=True, capture_output=True, check=False)
        self.assertEqual(res.returncode, 0, f"Node harness failed:\n{res.stderr}")
        out = json.loads(res.stdout)

        # XSS escaped & SVG data URI blocked
        self.assertNotIn("<script>", out["xss_script"])
        self.assertIn("&lt;script&gt;", out["xss_script"])
        self.assertIn("<b>bold</b>", out["xss_script"])
        self.assertNotIn("href=\"javascript:", out["xss_js_link"])
        self.assertNotIn("src=\"javascript:", out["xss_js_link"])
        self.assertNotIn("<img", out["xss_svg_data"])

        # Inline code protects URLs and asterisks
        self.assertIn("<code>curl https://example.com/a*b*c</code>", out["inline_code_url"])
        self.assertNotIn("<a href", out["inline_code_url"])
        self.assertNotIn("<em>", out["inline_code_url"])

        # Bare URL strips trailing period & uses noopener noreferrer, without breaking HTML entities
        self.assertIn(
            '<a href="https://example.com/test" target="_blank" rel="noopener noreferrer">https://example.com/test</a>.',
            out["bare_url_punct"],
        )
        self.assertIn(
            '<a href="https://example.com/?q=&quot;hi&quot;" target="_blank" rel="noopener noreferrer">https://example.com/?q=&quot;hi&quot;</a>.',
            out["bare_url_entity"],
        )

        # Table preserves pipe inside inline code & has no <p>/<br> wrappers
        self.assertTrue(out["table_with_code_pipe"].startswith('<div class="chat-tbl-wrap"><table>'))
        self.assertTrue(out["table_with_code_pipe"].endswith("</table></div>"))
        self.assertIn("<code>a | b</code>", out["table_with_code_pipe"])
        self.assertIn("<b>42</b>", out["table_with_code_pipe"])
        self.assertNotIn("<p>", out["table_with_code_pipe"])

        # Heading followed by single newline + body produces balanced tags (no stray </p>)
        self.assertEqual(out["heading_and_body"], "<h3>Title</h3><p>Body line</p>")

        # Unicode bullets render cleanly as <ul><li> without <p>/<br> wrapper
        self.assertEqual(out["unicode_bullets"], "<ul><li>First item</li><li>Second item</li></ul>")

        # Fenced code block escapes HTML, adds copy button, and is not wrapped in <p>
        self.assertIn('class="chat-copy-btn"', out["fenced_code"])
        self.assertIn("Hello &lt;world&gt;", out["fenced_code"])
        self.assertNotIn('<p><div class="chat-code-wrap', out["fenced_code"])
        self.assertNotIn("<br><div class=\"chat-code-wrap", out["fenced_code"])

        # Safe /api/blob/ image & query &amp; preservation
        self.assertIn('<img class="chat-img" src="/api/blob/chart.png"', out["safe_img"])
        self.assertIn('data-lightbox="/api/blob/chart.png"', out["safe_img"])
        self.assertIn('src="https://example.com/a.png?w=800&amp;copy=1"', out["img_query_amp"])
        self.assertIn('data-lightbox="https://example.com/a.png?w=800&amp;copy=1"', out["img_query_amp"])

        # Literal @@BLOCK0@@ never collides with internal placeholders or breaks attributes
        self.assertIn('alt="@@BLOCK0@@"', out["placeholder_img_collision"])
        self.assertIn('class="chat-code-wrap"', out["placeholder_img_collision"])
        self.assertEqual(out["placeholder_inline_collision"], "<p>See @@BLOCK0@@ and <code>inline</code></p>")

        # Backticks inside image URL never inject <code> into src/data-lightbox
        self.assertNotIn("<img", out["img_backtick_url"])


if __name__ == "__main__":
    unittest.main()
