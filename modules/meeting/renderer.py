"""Unified 1280x720 Swiss-Simplicity SVG renderer for Octo Live-Board.

Renders all 5 adaptive understanding layouts (flow, compare, cards, timeline, metrics)
plus the right-hand "Offen — bitte klären" column and bottom decision bar into one
crisp vector SVG — consumed directly by Teams Screen-Share (<canvas>) and Web preview.
"""
from __future__ import annotations

import re
import textwrap
from collections import defaultdict, deque
from typing import Any
from xml.sax.saxutils import escape

W, H = 1280, 720

VIEW_LABELS = {
    "flow": "ABLAUF & ARCHITEKTUR",
    "compare": "ENTSCHEIDUNG & VERGLEICH",
    "cards": "ÜBERBLICK & CLUSTER",
    "timeline": "PLAN & MEILENSTEINE",
    "metrics": "ZAHLEN & ROI",
}


def _esc(s: Any) -> str:
    return escape(str(s or "").strip())


def _wrap(text: Any, max_chars: int, max_lines: int) -> list[str]:
    clean = re.sub(r"\s+", " ", str(text or "").strip())
    if not clean:
        return []
    lines = textwrap.wrap(clean, width=max_chars, break_long_words=True)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        if len(lines[-1]) > 2:
            lines[-1] = lines[-1][:-1].rstrip() + "…"
    return lines


def _text_block(
    x: float,
    y: float,
    lines: list[str],
    size: int = 18,
    weight: int = 700,
    fill: str = "#111827",
    line_height: float | None = None,
    anchor: str = "start",
    font: str = "Inter, system-ui, Arial, sans-serif",
) -> str:
    if not lines:
        return ""
    lh = line_height or (size * 1.28)
    parts = [
        f'<text x="{x:.1f}" y="{y:.1f}" font-family="{font}" '
        f'font-size="{size}" font-weight="{weight}" fill="{fill}" text-anchor="{anchor}">'
    ]
    for i, ln in enumerate(lines):
        dy = "0" if i == 0 else f"{lh:.1f}"
        parts.append(f'<tspan x="{x:.1f}" dy="{dy}">{_esc(ln)}</tspan>')
    parts.append("</text>")
    return "".join(parts)


def _parse_mermaid(mmd: str) -> tuple[dict[str, str], list[tuple[str, str, str]]]:
    nodes: dict[str, str] = {}
    edges: list[tuple[str, str, str]] = []
    node_re = re.compile(r'([A-Za-z0-9_]+)\s*\[\s*"([^"]+)"\s*\]')
    edge_re = re.compile(
        r'([A-Za-z0-9_]+)(?:\s*\[\s*"[^"]+"\s*\])?\s*-+>\s*(?:\|\s*"?([^"|]+)"?\s*\|)?\s*([A-Za-z0-9_]+)'
    )
    for raw in str(mmd or "").splitlines():
        line = raw.strip()
        if not line or line.startswith(("flowchart", "graph", "sequenceDiagram", "%%")):
            continue
        for nid, label in node_re.findall(line):
            nodes[nid] = label
        em = edge_re.search(line)
        if em:
            src, lbl, dst = em.group(1), (em.group(2) or "").strip(), em.group(3)
            nodes.setdefault(src, src)
            nodes.setdefault(dst, dst)
            edges.append((src, lbl, dst))
    return nodes, edges


def _render_flow(state: dict[str, Any], lx: int, ly: int, lw: int, lh: int) -> str:
    nodes, edges = _parse_mermaid(state.get("mermaid", ""))
    if not nodes:
        return _text_block(lx + 24, ly + 90, ["Warte auf Gesprächsinhalt…"], size=22, fill="#6B7280")

    # Limit to 10 nodes for legibility
    keep_ids = list(nodes.keys())[:10]
    keep_set = set(keep_ids)
    edges = [(s, l, d) for (s, l, d) in edges if s in keep_set and d in keep_set]

    # Assign topological columns (left -> right)
    indeg: dict[str, int] = {n: 0 for n in keep_ids}
    adj: dict[str, list[str]] = defaultdict(list)
    for s, _, d in edges:
        if s != d:
            adj[s].append(d)
            indeg[d] += 1

    col_of: dict[str, int] = {}
    q = deque([n for n in keep_ids if indeg[n] == 0])
    if not q:
        q.append(keep_ids[0])
    for n in q:
        col_of[n] = 0
    while q:
        u = q.popleft()
        for v in adj[u]:
            cand = min(col_of[u] + 1, 3)
            if v not in col_of or cand > col_of[v]:
                col_of[v] = cand
                q.append(v)
    for n in keep_ids:
        col_of.setdefault(n, 0)

    cols: dict[int, list[str]] = defaultdict(list)
    for n in keep_ids:
        cols[col_of[n]].append(n)
    col_keys = sorted(cols.keys())
    n_cols = max(1, len(col_keys))

    pad_x, pad_top, pad_bot = 24, 56, 22
    usable_w = lw - 2 * pad_x
    usable_h = lh - pad_top - pad_bot
    gap_x = 46 if n_cols <= 3 else 30
    box_w = min(230, (usable_w - gap_x * (n_cols - 1)) / n_cols)
    total_w = n_cols * box_w + (n_cols - 1) * gap_x
    start_x = lx + (lw - total_w) / 2

    pos: dict[str, tuple[float, float, float, float]] = {}
    for ci, ck in enumerate(col_keys):
        items = cols[ck]
        cnt = len(items)
        gap_y = 22
        box_h = min(92, (usable_h - gap_y * max(0, cnt - 1)) / max(1, cnt))
        col_h = cnt * box_h + max(0, cnt - 1) * gap_y
        start_y = ly + pad_top + (usable_h - col_h) / 2
        bx = start_x + ci * (box_w + gap_x)
        for ri, nid in enumerate(items):
            by = start_y + ri * (box_h + gap_y)
            pos[nid] = (bx, by, box_w, box_h)

    svg: list[str] = []
    # Edges first
    for s, lbl, d in edges:
        if s not in pos or d not in pos:
            continue
        sx, sy, sw, sh = pos[s]
        dx, dy, dw, dh = pos[d]
        if col_of[s] < col_of[d]:
            x1, y1 = sx + sw, sy + sh / 2
            x2, y2 = dx - 4, dy + dh / 2
            mx = (x1 + x2) / 2
            path = f"M {x1:.1f} {y1:.1f} C {mx:.1f} {y1:.1f}, {mx:.1f} {y2:.1f}, {x2:.1f} {y2:.1f}"
            lx_p, ly_p = mx, (y1 + y2) / 2 - 8
        elif col_of[s] == col_of[d]:
            x1, y1 = sx + sw / 2, sy + sh
            x2, y2 = dx + dw / 2, dy - 4
            path = f"M {x1:.1f} {y1:.1f} L {x2:.1f} {y2:.1f}"
            lx_p, ly_p = x1 + 8, (y1 + y2) / 2
        else:
            x1, y1 = sx, sy + sh / 2
            x2, y2 = dx + dw + 4, dy + dh / 2
            mx = (x1 + x2) / 2
            path = f"M {x1:.1f} {y1:.1f} C {mx:.1f} {y1:.1f}, {mx:.1f} {y2:.1f}, {x2:.1f} {y2:.1f}"
            lx_p, ly_p = mx, (y1 + y2) / 2 - 8

        svg.append(
            f'<path d="{path}" fill="none" stroke="#111827" stroke-width="2.8" marker-end="url(#arrow)"/>'
        )
        if lbl:
            short = lbl[:18]
            bw = max(44, len(short) * 7.8 + 12)
            svg.append(
                f'<rect x="{lx_p - bw / 2:.1f}" y="{ly_p - 12:.1f}" width="{bw:.1f}" height="20" '
                f'rx="3" fill="#EFF6FF" stroke="#BFDBFE" stroke-width="1"/>'
            )
            svg.append(
                f'<text x="{lx_p:.1f}" y="{ly_p + 2:.1f}" font-family="Inter, Arial, sans-serif" '
                f'font-size="12.5" font-weight="800" fill="#1D4ED8" text-anchor="middle">{_esc(short)}</text>'
            )

    # Boxes
    for ci, ck in enumerate(col_keys):
        for nid in cols[ck]:
            bx, by, bw, bh = pos[nid]
            fill = "#FFFFFF" if ci == 0 else ("#F0FDF4" if ci == n_cols - 1 and n_cols > 1 else "#F9FAFB")
            accent = "#111827" if ci == 0 else ("#15803D" if ci == n_cols - 1 and n_cols > 1 else "#374151")
            svg.append(
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bw:.1f}" height="{bh:.1f}" '
                f'rx="6" fill="{fill}" stroke="{accent}" stroke-width="2.8"/>'
            )
            max_c = max(12, int((bw - 20) / 10.5))
            lines = _wrap(nodes[nid], max_c, 3)
            font_sz = 18 if len(lines) <= 2 else 15
            lh_px = font_sz * 1.25
            text_h = len(lines) * lh_px
            ty = by + (bh - text_h) / 2 + font_sz * 0.85
            svg.append(_text_block(bx + bw / 2, ty, lines, size=font_sz, weight=800, anchor="middle"))

    return "\n".join(svg)


def _render_compare(state: dict[str, Any], lx: int, ly: int, lw: int, lh: int) -> str:
    vd = state.get("view_data") or {}
    options = vd.get("options") if isinstance(vd.get("options"), list) else []
    options = options[:3]
    if not options:
        return _render_flow(state, lx, ly, lw, lh)

    n = len(options)
    pad = 20
    gap = 16
    cw = (lw - 2 * pad - gap * (n - 1)) / n
    ch = lh - 74
    cy = ly + 52
    svg: list[str] = []

    for i, opt in enumerate(options):
        ox = lx + pad + i * (cw + gap)
        name = str(opt.get("name") or f"Option {i + 1}")
        pros = opt.get("pros") if isinstance(opt.get("pros"), list) else []
        cons = opt.get("cons") if isinstance(opt.get("cons"), list) else []
        verdict = str(opt.get("verdict") or "").strip()

        svg.append(
            f'<rect x="{ox:.1f}" y="{cy}" width="{cw:.1f}" height="{ch}" '
            f'rx="6" fill="#FAFAFA" stroke="#111827" stroke-width="2.4"/>'
        )
        svg.append(f'<rect x="{ox:.1f}" y="{cy}" width="{cw:.1f}" height="48" rx="6" fill="#111827"/>')
        svg.append(
            _text_block(ox + 16, cy + 31, _wrap(name, max(16, int((cw - 24) / 11)), 1), size=20, weight=800, fill="#FFFFFF")
        )

        y = cy + 74
        max_c = max(18, int((cw - 44) / 9.2))
        for p in pros[:3]:
            lines = _wrap(p, max_c, 2)
            svg.append(f'<text x="{ox + 14:.1f}" y="{y}" font-family="monospace" font-size="18" font-weight="900" fill="#15803D">+</text>')
            svg.append(_text_block(ox + 34, y, lines, size=16, weight=600, fill="#111827"))
            y += len(lines) * 22 + 12

        y += 6
        for c in cons[:3]:
            lines = _wrap(c, max_c, 2)
            svg.append(f'<text x="{ox + 14:.1f}" y="{y}" font-family="monospace" font-size="18" font-weight="900" fill="#E11D48">−</text>')
            svg.append(_text_block(ox + 34, y, lines, size=16, weight=600, fill="#374151"))
            y += len(lines) * 22 + 12

        if verdict:
            vy = cy + ch - 56
            svg.append(f'<line x1="{ox + 12:.1f}" y1="{vy - 10}" x2="{ox + cw - 12:.1f}" y2="{vy - 10}" stroke="#D1D5DB" stroke-width="1.5"/>')
            svg.append(_text_block(ox + 14, vy + 10, _wrap(f"→ {verdict}", max_c + 2, 2), size=15, weight=800, fill="#1D4ED8"))

    return "\n".join(svg)


def _render_cards(state: dict[str, Any], lx: int, ly: int, lw: int, lh: int) -> str:
    vd = state.get("view_data") or {}
    columns = vd.get("columns") if isinstance(vd.get("columns"), list) else []
    columns = columns[:3]
    if not columns:
        return _render_flow(state, lx, ly, lw, lh)

    n = len(columns)
    pad = 20
    gap = 16
    cw = (lw - 2 * pad - gap * (n - 1)) / n
    ch = lh - 74
    cy = ly + 52
    accents = ["#111827", "#1D4ED8", "#15803D"]
    svg: list[str] = []

    for i, col in enumerate(columns):
        ox = lx + pad + i * (cw + gap)
        heading = str(col.get("heading") or f"Cluster {i + 1}")
        items = col.get("items") if isinstance(col.get("items"), list) else []
        acc = accents[i % len(accents)]

        svg.append(
            f'<rect x="{ox:.1f}" y="{cy}" width="{cw:.1f}" height="{ch}" '
            f'rx="6" fill="#FAFAFA" stroke="#111827" stroke-width="2"/>'
        )
        svg.append(f'<rect x="{ox:.1f}" y="{cy}" width="{cw:.1f}" height="8" rx="2" fill="{acc}"/>')
        svg.append(
            _text_block(ox + 14, cy + 36, _wrap(heading.upper(), max(16, int((cw - 24) / 10)), 1), size=16, weight=900, fill=acc, font="monospace")
        )

        y = cy + 62
        max_c = max(16, int((cw - 36) / 9.2))
        for item in items[:4]:
            lines = _wrap(item, max_c, 3)
            card_h = max(56, len(lines) * 23 + 22)
            if y + card_h > cy + ch - 10:
                break
            svg.append(
                f'<rect x="{ox + 12:.1f}" y="{y}" width="{cw - 24:.1f}" height="{card_h}" '
                f'rx="5" fill="#FFFFFF" stroke="#D1D5DB" stroke-width="1.5"/>'
            )
            svg.append(_text_block(ox + 22, y + 26, lines, size=16, weight=700, fill="#111827"))
            y += card_h + 12

    return "\n".join(svg)


def _render_timeline(state: dict[str, Any], lx: int, ly: int, lw: int, lh: int) -> str:
    vd = state.get("view_data") or {}
    steps = vd.get("steps") if isinstance(vd.get("steps"), list) else []
    steps = steps[:5]
    if not steps:
        return _render_flow(state, lx, ly, lw, lh)

    pad = 24
    cy = ly + 56
    avail_h = lh - 76
    step_h = min(84, (avail_h - 14 * (len(steps) - 1)) / max(1, len(steps)))
    line_x = lx + pad + 18
    svg: list[str] = []

    if len(steps) > 1:
        y_top = cy + step_h / 2
        y_bot = cy + (len(steps) - 1) * (step_h + 14) + step_h / 2
        svg.append(f'<line x1="{line_x}" y1="{y_top:.1f}" x2="{line_x}" y2="{y_bot:.1f}" stroke="#111827" stroke-width="3"/>')

    for i, st in enumerate(steps):
        y = cy + i * (step_h + 14)
        phase = str(st.get("phase") or f"Schritt {i + 1}")
        title = str(st.get("title") or "")
        owner = str(st.get("owner") or "").strip()
        when = str(st.get("when") or "").strip()

        svg.append(f'<circle cx="{line_x}" cy="{y + step_h / 2:.1f}" r="14" fill="#111827"/>')
        svg.append(
            f'<text x="{line_x}" y="{y + step_h / 2 + 5:.1f}" font-family="monospace" '
            f'font-size="14" font-weight="900" fill="#FFFFFF" text-anchor="middle">{i + 1}</text>'
        )

        bx = line_x + 28
        bw = lw - (bx - lx) - pad
        svg.append(
            f'<rect x="{bx:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{step_h:.1f}" '
            f'rx="6" fill="#FFFFFF" stroke="#111827" stroke-width="2"/>'
        )
        meta = " · ".join(x for x in (phase.upper(), when, owner) if x)
        svg.append(_text_block(bx + 16, y + 24, _wrap(meta, 56, 1), size=13, weight=800, fill="#1D4ED8", font="monospace"))
        svg.append(_text_block(bx + 16, y + 52, _wrap(title, 50, 2), size=18, weight=800, fill="#111827"))

    return "\n".join(svg)


def _render_metrics(state: dict[str, Any], lx: int, ly: int, lw: int, lh: int) -> str:
    vd = state.get("view_data") or {}
    kpis = vd.get("kpis") if isinstance(vd.get("kpis"), list) else []
    kpis = kpis[:4]
    formula = str(vd.get("formula") or "").strip()
    takeaway = str(vd.get("takeaway") or "").strip()
    if not kpis:
        return _render_flow(state, lx, ly, lw, lh)

    pad = 20
    gap = 16
    cols = 2 if len(kpis) > 1 else 1
    rows = (len(kpis) + cols - 1) // cols
    footer_h = 104 if (formula or takeaway) else 0
    grid_h = lh - 72 - footer_h - (16 if footer_h else 0)
    cw = (lw - 2 * pad - gap * (cols - 1)) / cols
    ch = min(172, (grid_h - gap * (rows - 1)) / max(1, rows))
    gy = ly + 52
    svg: list[str] = []

    for i, k in enumerate(kpis):
        r, c = divmod(i, cols)
        kx = lx + pad + c * (cw + gap)
        ky = gy + r * (ch + gap)
        basis = str(k.get("basis") or "assumption").lower()
        is_fact = basis == "fact"
        badge_bg = "#DCFCE7" if is_fact else "#FEF3C7"
        badge_fg = "#15803D" if is_fact else "#B45309"
        badge_txt = "FAKT" if is_fact else "ANNAHME"

        svg.append(
            f'<rect x="{kx:.1f}" y="{ky:.1f}" width="{cw:.1f}" height="{ch:.1f}" '
            f'rx="6" fill="#FAFAFA" stroke="#111827" stroke-width="2.4"/>'
        )
        svg.append(f'<rect x="{kx:.1f}" y="{ky:.1f}" width="8" height="{ch:.1f}" rx="2" fill="{badge_fg}"/>')

        # Badge top right
        svg.append(f'<rect x="{kx + cw - 100:.1f}" y="{ky + 12:.1f}" width="86" height="22" rx="4" fill="{badge_bg}"/>')
        svg.append(
            f'<text x="{kx + cw - 57:.1f}" y="{ky + 27:.1f}" font-family="monospace" '
            f'font-size="12" font-weight="900" fill="{badge_fg}" text-anchor="middle">{badge_txt}</text>'
        )

        svg.append(_text_block(kx + 22, ky + 30, _wrap(k.get("label", ""), 26, 1), size=14, weight=800, fill="#4B5563", font="monospace"))
        svg.append(_text_block(kx + 22, ky + 84, _wrap(k.get("value", "—"), 18, 1), size=36, weight=900, fill="#111827"))
        if k.get("sub"):
            svg.append(_text_block(kx + 22, ky + 118, _wrap(k.get("sub", ""), 34, 2), size=15, weight=600, fill="#374151"))

    if footer_h:
        fy = ly + lh - footer_h - 14
        svg.append(
            f'<rect x="{lx + pad}" y="{fy}" width="{lw - 2 * pad}" height="{footer_h}" '
            f'rx="6" fill="#111827"/>'
        )
        if formula:
            svg.append(_text_block(lx + pad + 18, fy + 32, _wrap(f"RECHNUNG: {formula}", 68, 1), size=15, weight=800, fill="#93C5FD", font="monospace"))
        if takeaway:
            svg.append(_text_block(lx + pad + 18, fy + (66 if formula else 44), _wrap(takeaway, 62, 2), size=18, weight=700, fill="#FFFFFF"))

    return "\n".join(svg)


def render_board_svg(state: dict[str, Any]) -> str:
    title = str(state.get("title") or "Octo Live-Board")
    view_type = str(state.get("view_type") or "flow").lower()
    if view_type not in VIEW_LABELS:
        view_type = "flow"
    paused = bool(state.get("paused"))
    version = int(state.get("version") or 0)
    topics = state.get("missing_topics") if isinstance(state.get("missing_topics"), list) else []
    decisions = state.get("decisions") if isinstance(state.get("decisions"), list) else []
    last_screen = str(state.get("last_screen_note") or "").strip()

    dot_color = "#D97706" if paused else "#16A34A"
    pill_bg = "#D97706" if paused else "#111827"
    pill_txt = f"PAUSIERT · v{version}" if paused else f"LIVE · v{version}"

    # Left main panel (62%)
    lx, ly, lw, lh = 24, 108, 776, 528
    # Right questions panel (38%)
    rx, ry, rw, rh = 818, 108, W - 818 - 24, 528

    if view_type == "compare":
        left_body = _render_compare(state, lx, ly, lw, lh)
    elif view_type == "cards":
        left_body = _render_cards(state, lx, ly, lw, lh)
    elif view_type == "timeline":
        left_body = _render_timeline(state, lx, ly, lw, lh)
    elif view_type == "metrics":
        left_body = _render_metrics(state, lx, ly, lw, lh)
    else:
        left_body = _render_flow(state, lx, ly, lw, lh)

    # Right column: up to 4 open/resolved questions
    sorted_topics = sorted(
        topics,
        key=lambda t: (1 if t.get("status") == "resolved" else 0, 0 if t.get("priority") == "high" else 1),
    )[:4]
    right_cards: list[str] = []
    ty = ry + 50
    card_gap = 12
    card_h = 108 if len(sorted_topics) >= 4 else 142
    for t in sorted_topics:
        resolved = t.get("status") == "resolved"
        color = "#15803D" if resolved else ("#E11D48" if t.get("priority") == "high" else "#D97706")
        bg = "#F0FDF4" if resolved else "#FAFAFA"
        cat = ("✓ GEKLÄRT · " if resolved else "● ") + str(t.get("category") or "OFFEN").upper()

        right_cards.append(
            f'<rect x="{rx + 16}" y="{ty}" width="{rw - 32}" height="{card_h}" '
            f'rx="5" fill="{bg}" stroke="#111827" stroke-width="1.8"/>'
        )
        right_cards.append(f'<rect x="{rx + 16}" y="{ty}" width="8" height="{card_h}" rx="2" fill="{color}"/>')
        right_cards.append(_text_block(rx + 34, ty + 24, _wrap(cat, 34, 1), size=13, weight=900, fill=color, font="monospace"))
        q_lines = _wrap(t.get("question", ""), 32, 2 if card_h < 120 else 3)
        right_cards.append(_text_block(rx + 34, ty + 50, q_lines, size=18 if card_h < 120 else 20, weight=800, fill="#111827"))
        if t.get("answer"):
            ans_y = ty + card_h - 14
            right_cards.append(_text_block(rx + 34, ans_y, _wrap(f"→ {t['answer']}", 38, 1), size=13.5, weight=700, fill="#15803D"))
        ty += card_h + card_gap

    # Bottom bar
    dec_txt = str(decisions[0]) if decisions else "Live-Protokoll aktiv — Erkenntnisse erscheinen hier automatisch"
    screen_badge = ""
    if last_screen:
        screen_badge = (
            f'<rect x="{W - 210}" y="{H - 50}" width="186" height="32" rx="4" fill="#1E3A8A"/>'
            f'<text x="{W - 117}" y="{H - 29}" font-family="monospace" font-size="13" font-weight="800" '
            f'fill="#DBEAFE" text-anchor="middle">FOLIE EINGELESEN</text>'
        )

    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">
  <defs>
    <marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
      <path d="M 0 1 L 10 5 L 0 9 z" fill="#111827"/>
    </marker>
  </defs>
  <rect width="{W}" height="{H}" fill="#F8F9FA"/>

  <!-- Header -->
  <rect x="0" y="0" width="{W}" height="90" fill="#FFFFFF"/>
  <rect x="0" y="88" width="{W}" height="3" fill="#111827"/>
  <circle cx="34" cy="45" r="10" fill="{dot_color}"/>
  {_text_block(58, 56, _wrap(title, 46, 1), size=32, weight=900, fill="#111827")}
  <rect x="{W - 224}" y="22" width="200" height="46" rx="6" fill="{pill_bg}"/>
  <text x="{W - 124}" y="52" font-family="monospace" font-size="19" font-weight="800" fill="#FFFFFF" text-anchor="middle">{_esc(pill_txt)}</text>

  <!-- Left Main Panel -->
  <rect x="{lx}" y="{ly}" width="{lw}" height="{lh}" rx="6" fill="#FFFFFF" stroke="#111827" stroke-width="2.8"/>
  <text x="{lx + 20}" y="{ly + 32}" font-family="monospace" font-size="16" font-weight="900" fill="#374151">{_esc(VIEW_LABELS[view_type])}</text>
  {left_body}

  <!-- Right Questions Panel -->
  <rect x="{rx}" y="{ry}" width="{rw}" height="{rh}" rx="6" fill="#FFFFFF" stroke="#111827" stroke-width="2.8"/>
  <text x="{rx + 20}" y="{ry + 32}" font-family="monospace" font-size="16" font-weight="900" fill="#E11D48">OFFEN — BITTE KLÄREN</text>
  {"".join(right_cards)}

  <!-- Bottom Decision Strip -->
  <rect x="0" y="{H - 68}" width="{W}" height="68" fill="#111827"/>
  <text x="26" y="{H - 25}" font-family="monospace" font-size="22" font-weight="900" fill="#4ADE80">✓</text>
  {_text_block(58, H - 25, _wrap(dec_txt, 68 if not last_screen else 54, 1), size=22, weight=700, fill="#FFFFFF")}
  {screen_badge}
</svg>'''


def render_flow_svg(state: dict[str, Any]) -> str:
    """Standalone responsive SVG for the flow diagram only (zero external CDN needed)."""
    body = _render_flow(state, 0, -34, 780, 440)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 780 410" width="100%">'
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        '<path d="M 0 1 L 10 5 L 0 9 z" fill="#111827"/></marker></defs>'
        f'{body}</svg>'
    )
