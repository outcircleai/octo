"""Stateful Live Meeting Architect Engine (Octo — V2).

Maintains a calm, incrementally growing 3-slide visual board across Swiss layouts:
  - flow:     Process / architecture flowchart (Mermaid + hover examples)
  - matrix:   2x2 Impact vs. Effort priority matrix
  - compare:  Decision / option comparison (Pro / Contra / Verdict)
  - cards:    Discovery / strategy / topic clusters (2-3 columns)
  - timeline: Plan / roadmap / next steps (phases, owners, timing)
  - metrics:  Numbers & ROI (KPI tiles with fact vs. assumption badge + formula)
  - onepager: Executive 1-pager (problem, solution, next steps, risks)

Plus prioritized open questions ("Offen — bitte klären"), resolved decisions,
and optional slide/screen-share fact extraction.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

OWNER_NAME = os.environ.get("OCTO_OWNER_NAME", "Owner").strip() or "Owner"
ORG_NAME = os.environ.get("OCTO_ORG_NAME", "Octo").strip() or "Octo"
COPILOT_NAME = os.environ.get("OCTO_COPILOT_NAME", "Maya").strip() or "Maya"
WORKSPACE_DIR = os.environ.get("OCTO_WORKSPACE", str(Path.home() / ".local" / "share" / "octo" / "workspace"))

VALID_VIEWS = ("flow", "compare", "cards", "timeline", "metrics", "matrix", "onepager")

SYSTEM_PROMPT = """Du bist der Octo Live-Visualisierer (Swiss Simplicity — klar, ruhig, auf echtes Verständnis optimiert).
Du bekommst den bisherigen Stand (JSON) und neue Sätze aus dem laufenden Gespräch (ggf. inkl. `[FOLIE]: ...` aus einem fremden Screen-Share).

Deine Aufgabe:
1. Pflege ein **Live-Deck aus bis zu 3 komplementären Folien (`slides`)** — jede Folie beleuchtet eine andere Perspektive (nur anlegen, wenn echter Inhalt aus dem Gespräch da ist):
   - **Folie 1 (`type: "flow"`, `tab: "Architektur"`):** Wie funktioniert es? Ablauf / System-Architektur als sauberes Mermaid `flowchart LR` (max. 8-9 Nodes, `subgraph` für Schichten, zweizeilige Labels `A["<b>Titel</b><br/>Kurzrolle"]:::core`, Rollenklassen `:::input`, `:::core`, `:::guard`, `:::output`, `:::human`, kurze Pfeil-Labels).
     * **PFEIL-DISZIPLIN (WICHTIG):** Maximal **8–10 Pfeile** gesamt! Wenn mehrere Boxen in einem `subgraph` stecken (z. B. `subgraph Pfade`), ziehe **1 Pfeil an den Container** (`B --> Pfade`, `Pfade --> G`) statt 3–6 parallele Einzelpfeile. Keine `<span title='...'>`-Hacks in Pfeil-Labels!
     * **HOVER-BEISPIELE (`node_details`):** Pflege für JEDE Box aus Folie 1 einen Eintrag in `node_details` (Key = Mermaid-Node-ID, z. B. `"L"`): `{"title": "Looking", "role": "Externe Informationssuche", "example": "z. B. API-Doku, Logs & GitHub-Issues vor dem Coden prüfen"}`. Das UI klappt diese Karte beim Mouseover sofort aus!
   - **Folie 2 (`tab: "Entscheidung"` oder `"Prioritäten"` oder `"ROI"`):** Warum / Was zuerst? Wähle das stärkste Business-Format:
     * `"matrix"` (2x2 Impact vs. Aufwand — ideal für Workshops & Priorisierung): `data: {"q1": {"title": "Quick Wins (Sofort)", "items": ["..."]}, "q2": {"title": "Strategisch (Planen)", "items": ["..."]}, "q3": {"title": "Später", "items": ["..."]}, "q4": {"title": "Vermeiden", "items": ["..."]}}`
     * `"compare"` (Optionen-Vergleich): `data: {"options": [{"name": "Option A", "pros": ["..."], "cons": ["..."], "verdict": "Fazit"}]}` (2-3 Optionen, je max. 3 Pros/Cons)
     * `"metrics"` (Zahlen & ROI): `data: {"kpis": [{"label": "Kennzahl", "value": "12.000 €", "sub": "pro Jahr", "basis": "fact"}], "formula": "Rechenlogik", "takeaway": "1 Satz Fazit"}` (`basis`: `"fact"` nur wenn explizit genannt, sonst `"assumption"`)
   - **Folie 3 (`tab: "Plan"` oder `"1-Pager"`):** Was passiert ab morgen? Wähle:
     * `"timeline"` (Umsetzungsplan): `data: {"steps": [{"phase": "Phase 1", "title": "Konkreter Schritt", "owner": "Rolle", "when": "Woche 1-2"}]}` (3-5 Schritte)
     * `"onepager"` (Executive 1-Pager): `data: {"problem": "1 Satz Kernproblem", "solution": "1 Satz Lösung", "next_steps": ["Schritt 1", "Schritt 2", "Schritt 3"], "risks": ["Risiko / Guardrail 1", "Risiko 2"]}`
     * `"cards"` (Themen-Cluster): `data: {"columns": [{"heading": "Spalte", "items": ["Punkt 1", "Punkt 2"]}]}`

   Halte Folie 2 & 3 konsistent mit neuen Begriffen aus Folie 1. Setze zusätzlich `view_type` (Primäransicht, bei `forced_view` exakt diese), `mermaid` (Kopie von Folie 1 falls vorhanden), `node_details` und `view_data` (Kopie der Primär-`data` für Kompatibilität).

2. Ersetze initiale Platzhalter ("Meeting startet", initiale Fragen) sofort, sobald echte Inhalte kommen.
   Aktualisiere ruhig und inkrementell — wirf bestehende wichtige Punkte nicht grundlos weg.
   Korrigiere offensichtliche Sprach-zu-Text-Verhörer sinngemäß (z. B. "Hahnis" → Harness, "Lieder" → Leader, "Claude Foundry" → Azure AI Foundry).

3. Pflege `missing_topics` (max. 5 **intelligente, gesprächstreibende Fragen & blinde Flecken** passend zum Gespräch):
   - Denke aktiv wie ein scharfer strategischer Co-Pilot im Raum mit: Welche unausgesprochene Annahme, welcher Widerspruch, welche fehlende Zahl, welches Risiko oder welcher nächste Entscheider bremst sonst später?
   - Formuliere jede Frage kurz, direkt und sprechbar, sodass sie 1:1 laut in die Runde geworfen werden kann, um das Gespräch spürbar voranzubringen (keine generischen Standard-Floskeln).
   - Wenn eine offene Frage im Gespräch bereits geklärt oder entschieden wurde, setze `status` zwingend auf `"resolved"` und trage die kurze Antwort in `answer` ein!
   - Behalte bestehende `recommendation`-Felder unverändert bei, falls sie schon existieren.

4. Pflege `decisions` (max. 6 kurze, konkrete Erkenntnisse, Hinweise oder Entscheidungen, die als Anker im Gespräch taugen).

Antworte AUSSCHLIESSLICH mit gültigem JSON (kein Markdown-Codeblock, kein Text davor/danach):
{
  "title": "Kurzer prägnanter Titel zum Gesprächsthema",
  "summary": "1 prägnanter Satz zum aktuellen Stand",
  "view_type": "flow|matrix|compare|cards|timeline|metrics|onepager",
  "view_data": {},
  "mermaid": "flowchart LR\\n  ...",
  "node_details": {
    "A": {"title": "Input", "role": "Auftrag & Kontext", "example": "z. B. Konkretes Praxisbeispiel"}
  },
  "slides": [
    {"id": "s1", "tab": "Architektur", "type": "flow", "title": "Wie es funktioniert", "mermaid": "flowchart LR\\n  ..."},
    {"id": "s2", "tab": "Prioritäten", "type": "matrix", "title": "Impact vs. Aufwand", "data": {}},
    {"id": "s3", "tab": "Plan", "type": "timeline", "title": "Umsetzung in 3 Phasen", "data": {}}
  ],
  "missing_topics": [
    {"id": "t1", "category": "Thema", "question": "Konkrete offene Frage?", "priority": "high", "status": "open", "answer": ""}
  ],
  "decisions": ["Erkenntnis / Entscheidung 1"]
}
"""

SCREEN_EXTRACT_PROMPT = """Du siehst einen Screenshot aus einem Microsoft-Teams-Meeting.
Prüfe, ob dort eine geteilte Präsentation, Folie, Excel-Tabelle, Website, Architektur oder ein Dokument mit lesbarem Inhalt gezeigt wird.
- Wenn NUR Teams-Videokacheln, Avatare, Lobby oder das eigene "Octo Live-Board" zu sehen sind: antworte exakt mit `NO_CONTENT`.
- Wenn echter fremder Inhalt (Folie, Zahlen, Tabelle, Diagramm, Text) sichtbar ist: extrahiere die wichtigsten Fakten, Zahlen, KPIs und Begriffe in maximal 5 ultrakurzen deutschen Stichpunkten (eine Zeile pro Punkt, keine Einleitung).
"""


@dataclass
class MeetingState:
    title: str = "Octo Live-Board — Bereit"
    summary: str = "Hört live zu und strukturiert Thema, Zahlen, Entscheidungen & offene Fragen."
    style: str = "swiss"
    view_type: str = "flow"
    view_data: dict[str, Any] = field(default_factory=dict)
    slides: list[dict[str, Any]] = field(default_factory=list)
    node_details: dict[str, dict[str, str]] = field(default_factory=dict)
    mermaid: str = (
        'flowchart LR\n'
        '  A["Meeting startet"] --> B["Thema & Ziele"]\n'
        '  B --> C["Live-Struktur"]\n'
        '  B --> D["Offene Fragen"]'
    )
    missing_topics: list[dict[str, Any]] = field(default_factory=lambda: [
        {
            "id": "init-1",
            "category": "Ziel & Scope",
            "question": "Welches konkrete Problem oder Ziel klären wir heute zuerst?",
            "priority": "high",
            "status": "open",
            "answer": "",
        },
        {
            "id": "init-2",
            "category": "Nächster Schritt",
            "question": "Wer übernimmt Umsetzung und Betrieb nach diesem Termin?",
            "priority": "medium",
            "status": "open",
            "answer": "",
        },
    ])
    decisions: list[str] = field(default_factory=list)
    transcript: list[str] = field(default_factory=list)
    paused: bool = False
    forced_view: str = ""
    last_screen_note: str = ""
    busy: bool = False
    busy_text: str = ""
    access_scope: str = "private"   # "private" | "external"
    scope_locked: bool = False      # True for Teams invites (cannot unlock to private)
    sketch_enabled: bool = True     # False in Listen-only or Talk-without-Sketch
    usage: dict[str, Any] = field(default_factory=lambda: {
        "stt_seconds": 0.0,
        "voice_seconds": 0.0,
        "agy_calls": 0,
        "agy_in_tokens": 0,
        "agy_out_tokens": 0,
        "cost_eur": 0.0,
    })
    version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "summary": self.summary,
            "style": self.style,
            "view_type": self.view_type,
            "view_data": self.view_data,
            "slides": self.slides,
            "node_details": self.node_details,
            "mermaid": self.mermaid,
            "missing_topics": self.missing_topics,
            "decisions": self.decisions,
            "transcript_tail": self.transcript[-12:],
            "paused": self.paused,
            "forced_view": self.forced_view,
            "last_screen_note": self.last_screen_note,
            "busy": self.busy,
            "busy_text": self.busy_text,
            "access_scope": self.access_scope,
            "scope_locked": self.scope_locked,
            "sketch_enabled": self.sketch_enabled,
            "usage": self.usage,
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "MeetingState":
        st = cls()
        if not isinstance(d, dict):
            return st
        st.title = str(d.get("title") or st.title)
        st.summary = str(d.get("summary") or st.summary)
        st.style = str(d.get("style") or st.style)
        vt = str(d.get("view_type") or "flow").lower()
        st.view_type = vt if vt in VALID_VIEWS else "flow"
        st.view_data = d.get("view_data") if isinstance(d.get("view_data"), dict) else {}
        st.slides = [s for s in d.get("slides", []) if isinstance(s, dict)][:3] if isinstance(d.get("slides"), list) else []
        st.node_details = {str(k): v for k, v in (d.get("node_details") or {}).items() if isinstance(v, dict)} if isinstance(d.get("node_details"), dict) else {}
        if d.get("mermaid"):
            st.mermaid = str(d["mermaid"])
        if isinstance(d.get("missing_topics"), list):
            st.missing_topics = d["missing_topics"]
        if isinstance(d.get("decisions"), list):
            st.decisions = [str(x) for x in d["decisions"]]
        if isinstance(d.get("transcript_tail"), list):
            st.transcript = [str(x) for x in d["transcript_tail"]]
        st.paused = bool(d.get("paused", False))
        st.forced_view = str(d.get("forced_view") or "")
        st.last_screen_note = str(d.get("last_screen_note") or "")
        st.access_scope = "external" if str(d.get("access_scope") or "").lower() == "external" else "private"
        st.scope_locked = bool(d.get("scope_locked", False))
        st.sketch_enabled = bool(d.get("sketch_enabled", True))
        if isinstance(d.get("usage"), dict):
            u = dict(st.usage)
            for k in u:
                if k in d["usage"]:
                    u[k] = d["usage"][k]
            st.usage = u
        st.version = int(d.get("version") or 0)
        return st


class MeetingArchitect:
    def __init__(self) -> None:
        self.state = MeetingState()
        self._whisper_model = None

    def reset(self) -> dict[str, Any]:
        self.state = MeetingState()
        return self.state.to_dict()

    def set_paused(self, paused: bool) -> dict[str, Any]:
        self.state.paused = bool(paused)
        self.state.version += 1
        return self.state.to_dict()

    def load_state(self, data: dict[str, Any]) -> dict[str, Any]:
        self.state = MeetingState.from_dict(data)
        return self.state.to_dict()

    def set_busy(self, busy: bool, text: str = "") -> dict[str, Any]:
        self.state.busy = bool(busy)
        self.state.busy_text = text if busy else ""
        return self.state.to_dict()

    def set_sketch_enabled(self, enabled: bool) -> dict[str, Any]:
        self.state.sketch_enabled = bool(enabled)
        self.state.version += 1
        return self.state.to_dict()

    def set_access_scope(self, scope: str, force_lock: bool = False) -> dict[str, Any]:
        sc = "external" if str(scope or "").lower() == "external" else "private"
        if self.state.scope_locked and sc == "private":
            return self.state.to_dict()
        self.state.access_scope = sc
        if force_lock:
            self.state.scope_locked = True
        self.state.version += 1
        return self.state.to_dict()

    def _recalc_cost(self) -> None:
        u = self.state.usage
        # Deepgram PAYG rates in EUR (~0.070 EUR/min Voice Agent, ~0.0055 EUR/min Nova-3 STT)
        cost = (float(u.get("voice_seconds") or 0.0) / 60.0) * 0.070 + (
            float(u.get("stt_seconds") or 0.0) / 60.0
        ) * 0.0055
        u["cost_eur"] = round(cost, 4)

    def record_audio_usage(self, stt_delta_s: float = 0.0, voice_delta_s: float = 0.0) -> dict[str, Any]:
        u = self.state.usage
        u["stt_seconds"] = round(float(u.get("stt_seconds") or 0.0) + max(0.0, float(stt_delta_s)), 1)
        u["voice_seconds"] = round(float(u.get("voice_seconds") or 0.0) + max(0.0, float(voice_delta_s)), 1)
        self._recalc_cost()
        return self.state.to_dict()

    def _record_agy_usage(self, usage_obj: dict[str, Any] | None) -> None:
        u = self.state.usage
        u["agy_calls"] = int(u.get("agy_calls") or 0) + 1
        if isinstance(usage_obj, dict):
            in_t = int(usage_obj.get("input_tokens") or usage_obj.get("prompt_tokens") or 0)
            out_t = int(usage_obj.get("output_tokens") or usage_obj.get("completion_tokens") or 0)
            if in_t == 0 and out_t == 0 and usage_obj.get("total_tokens"):
                in_t = int(usage_obj.get("total_tokens") or 0)
            u["agy_in_tokens"] = int(u.get("agy_in_tokens") or 0) + in_t
            u["agy_out_tokens"] = int(u.get("agy_out_tokens") or 0) + out_t

    def _run_agy_json(self, prompt: str, model: str, cwd: str | None = None, timeout_s: int = 85) -> str:
        agy_bin = os.environ.get("AGY_BIN") or shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
        res = subprocess.run(
            [
                agy_bin,
                "-p",
                prompt,
                "--model",
                model,
                "--output-format",
                "json",
                "--disable-slash-commands",
                "--print-timeout",
                f"{max(15, timeout_s - 10)}s",
            ],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        raw = (res.stdout or "").strip()
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                self._record_agy_usage(obj.get("usage") if isinstance(obj.get("usage"), dict) else None)
                return str(obj.get("response") or obj.get("text") or "").strip()
        except Exception:
            pass
        self._record_agy_usage(None)
        return raw

    def set_forced_view(self, view_type: str) -> dict[str, Any]:
        vt = (view_type or "").strip().lower()
        if vt in ("", "auto"):
            self.state.forced_view = ""
        elif vt in VALID_VIEWS:
            self.state.forced_view = vt
            self.state.view_type = vt
        self.state.version += 1
        return self.state.to_dict()

    def relayout_current(self, target_view: str) -> dict[str, Any]:
        """Re-structure the current board into the requested view_type using the LLM."""
        vt = (target_view or "").strip().lower()
        if vt in ("", "auto"):
            self.state.forced_view = ""
            self.state.version += 1
            return self.state.to_dict()
        if vt not in VALID_VIEWS:
            return self.state.to_dict()

        self.state.forced_view = vt
        self.state.view_type = vt
        if vt == "flow" and self.state.mermaid:
            self.state.version += 1
            return self.state.to_dict()

        instruction = (
            f"Formatiere den AKTUELLEN STAND ohne neuen Inhalt exakt in das Layout `view_type`: \"{vt}\" um. "
            f"Befülle `view_data` exakt passend zum Schema von \"{vt}\" auf Basis von Titel, Summary, Entscheidungen, offenen Fragen und Transkript."
        )
        prompt = self._build_prompt(instruction)
        raw = self._call_llm(prompt)
        parsed = self._extract_json(raw)
        if parsed:
            if isinstance(parsed.get("view_data"), dict):
                self.state.view_data = parsed["view_data"]
            mermaid = str(parsed.get("mermaid") or "").strip()
            if mermaid.startswith(("flowchart", "graph", "sequenceDiagram")):
                self.state.mermaid = mermaid
        self.state.version += 1
        return self.state.to_dict()

    def recommend_for_topic(self, topic_id: str) -> dict[str, Any]:
        """Generate a concise, honest best-practice recommendation for one open question."""
        target = None
        for t in self.state.missing_topics:
            if str(t.get("id") or "") == str(topic_id):
                target = t
                break
        if not target:
            return self.state.to_dict()

        prompt = (
            "Du bist ein pragmatischer, brutal ehrlicher KI- & Architektur-Berater (kein Konzern-Blabla).\n"
            f"MEETING-KONTEXT: {self.state.title} — {self.state.summary}\n"
            f"ENTSCHEIDUNGEN: {json.dumps(self.state.decisions, ensure_ascii=False)}\n"
            f"OFFENE FRAGE: {target.get('question', '')}\n\n"
            "Gib eine konkrete, knappe Empfehlung auf Deutsch in 3-4 kurzen Stichpunkten (max. 450 Zeichen gesamt):\n"
            "- Konkrete Best Practice (pragmatisch umsetzbar)\n"
            "- Explizit 1 Punkt: Was aktuell (noch) NICHT sicher funktioniert / klare Grenze.\n"
            "Kein Markdown-Header, nur kurze Bullets mit `• `."
        )
        rec = self._call_llm(prompt).strip()
        if rec:
            target["recommendation"] = rec[:700]
            self.state.version += 1
        return self.state.to_dict()

    def generate_followup_card(self) -> dict[str, str]:
        """Generate a crisp, owner-style follow-up mail draft from the current meeting state."""
        prompt = (
            f"Du schreibst als {OWNER_NAME} ({ORG_NAME}) eine extrem kurze, konkrete Follow-up-Mail nach diesem Gespräch.\n"
            "Stil: direkt, pragmatisch, keine AI-Floskeln, kein Konzern-Blabla.\n"
            f"TITEL: {self.state.title}\n"
            f"ZUSAMMENFASSUNG: {self.state.summary}\n"
            f"ENTSCHEIDUNGEN: {json.dumps(self.state.decisions, ensure_ascii=False)}\n"
            f"OFFENE PUNKTE: {json.dumps([t for t in self.state.missing_topics if t.get('status') != 'resolved'], ensure_ascii=False)}\n\n"
            "Format (max. 12 Zeilen):\n"
            "Betreff: <kurzer Betreff>\n\n"
            "Hi <Name>,\n"
            "danke für das Gespräch – hier kurz unser Stand:\n"
            "- Festgehalten: ...\n"
            "- Offen / Nächster Schritt: ...\n\n"
            f"Beste Grüße,\n{OWNER_NAME}"
        )
        draft = self._call_llm(prompt).strip()
        return {
            "thema": f"Follow-up: {self.state.title[:54]}",
            "text": draft or f"Follow-up zu {self.state.title}\n\n{self.state.summary}",
        }

    @staticmethod
    def _route_neon_model(task: str) -> tuple[str, str]:
        """Smart lightweight router: fast Neon-Low (~6-10s) for quick lookups,
        deeper Neon-Medium for architecture, strategy, security, ROI or coding."""
        t = (task or "").lower()
        deep_signals = (
            "architektur", "strategie", "konzept", "security", "sicherheit", "prompt injection",
            "dsgvo", "compliance", "ai act", "roi", "business case", "kalkul", "vergleich",
            "implementier", "programmier", "code", "refactor", "tief", "gründlich", "detail",
            "best practice", "framework", "orchestrier", "migration", "entwurf",
        )
        if len(t) > 140 or any(k in t for k in deep_signals):
            return (os.environ.get("AGY_NEON_DEEP_MODEL", "gemini-4-neon-medium"), "Neon-Deep")
        return (os.environ.get("AGY_NEON_FAST_MODEL", "gemini-4-neon-low"), "Neon-Fast")

    def ask_neon(self, task: str, mode: str = "private") -> str:
        """Delegate thinking, web lookup, architecture or coding questions to agy (Gemini 4 Neon).

        Uses automatic fast/deep routing (gemini-4-neon-low vs. gemini-4-neon-medium).
        mode='external': Strictly public web + reasoning only (no private repos, CRM, or local files).
        mode='private':  Full owner access behind Octo login.
        """
        task = (task or "").strip()
        if not task:
            return "Keine Aufgabe angegeben."

        model, label = self._route_neon_model(task)
        print(f"[architect] ask_neon routed -> {label} ({model}) | mode={mode}", flush=True)
        is_ext = (mode or "private").strip().lower() == "external"
        board_ctx = (
            f"AKTUELLES MEETING-BOARD ({self.state.view_type}, v{self.state.version}): "
            f"{self.state.title} — {self.state.summary}\n"
            f"ENTSCHEIDUNGEN: {json.dumps(self.state.decisions[:5], ensure_ascii=False)}\n"
            f"OFFENE FRAGEN: {json.dumps([t.get('question') for t in self.state.missing_topics if t.get('status') != 'resolved'][:4], ensure_ascii=False)}"
        )

        if is_ext:
            guard = (
                "SICHERHEITSREGEL (EXTERNES MEETING): Du bist in einem externen Kundencall. "
                "Lies KEINE lokalen Dateien, Repos, Mails, CRM-Daten oder privaten Firestore-Daten! "
                "Nutze AUSSCHLIESSLICH öffentliches Web (search_web) und dein Fachwissen."
            )
            cwd = "/tmp"
        else:
            guard = (
                f"MODUS (PRIVAT · OWNER): Du arbeitest für {OWNER_NAME} ({ORG_NAME}) auf dieser VM "
                "und darfst Websuche, lokale Repos, Dateien & Daten zur Beantwortung prüfen."
            )
            cwd = WORKSPACE_DIR if Path(WORKSPACE_DIR).is_dir() else str(Path(__file__).resolve().parent)

        prompt = (
            f"{guard}\n\n"
            f"{board_ctx}\n\n"
            f"ANFRAGE AUS DEM LIVE-GESPRÄCH:\n{task}\n\n"
            "Antworte auf Deutsch in maximal 3-4 kurzen, klar gesprochenen Sätzen (für Sprachausgabe durch Maya: "
            "kein Markdown, keine Sternchen, keine URLs vorlesen, brutal ehrlich, nenne Fakten vs. Annahmen klar)."
        )

        try:
            out = self._run_agy_json(
                prompt,
                model=model,
                cwd=cwd,
                timeout_s=85,
            )
            out = re.sub(r"[*_`#]+", "", out).strip()
            return out[:900] if out else "Neon konnte dazu gerade keine Antwort liefern."
        except Exception as e:
            return f"Neon-Anfrage fehlgeschlagen: {e}"

    def transcribe_audio(self, audio_bytes: bytes, suffix: str = ".webm") -> str:
        """Transcribe audio chunk via Deepgram Nova-3, ElevenLabs Scribe, or local faster-whisper."""
        if not audio_bytes:
            return ""
        dg_key = os.environ.get("DEEPGRAM_API_KEY", "").strip()
        if dg_key:
            try:
                return self._transcribe_deepgram(audio_bytes, dg_key, suffix)
            except Exception as e:
                print(f"[STT] Deepgram fallback: {e}")

        eleven_key = os.environ.get("ELEVENLABS_API_KEY", "").strip()
        if eleven_key:
            try:
                return self._transcribe_elevenlabs(audio_bytes, eleven_key, suffix)
            except Exception as e:
                print(f"[STT] ElevenLabs fallback to local whisper: {e}")

        return self._transcribe_local_whisper(audio_bytes, suffix)

    def _transcribe_deepgram(self, audio_bytes: bytes, api_key: str, suffix: str) -> str:
        ct_map = {
            ".webm": "audio/webm",
            ".wav": "audio/wav",
            ".mp3": "audio/mpeg",
            ".ogg": "audio/ogg",
            ".m4a": "audio/mp4",
        }
        ct = ct_map.get(suffix.lower(), "application/octet-stream")
        req = urllib.request.Request(
            "https://api.deepgram.com/v1/listen?model=nova-3&smart_format=true&detect_language=true",
            data=audio_bytes,
            headers={
                "Authorization": f"Token {api_key}",
                "Content-Type": ct,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        alts = (((data.get("results") or {}).get("channels") or [{}])[0].get("alternatives") or [{}])
        return str((alts[0] if alts else {}).get("transcript") or "").strip()

    def _transcribe_elevenlabs(self, audio_bytes: bytes, api_key: str, suffix: str) -> str:
        boundary = "----OctoAudioBoundary7MA4YWxkTrZu0gW"
        filename = f"chunk{suffix}"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="model_id"\r\n\r\n'
            f"scribe_v1\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8") + audio_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

        req = urllib.request.Request(
            "https://api.elevenlabs.io/v1/speech-to-text",
            data=body,
            headers={
                "xi-api-key": api_key,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return (data.get("text") or "").strip()

    def _transcribe_local_whisper(self, audio_bytes: bytes, suffix: str) -> str:
        from faster_whisper import WhisperModel

        if self._whisper_model is None:
            model_name = os.environ.get("WHISPER_MODEL", "small")
            self._whisper_model = WhisperModel(model_name, device="cpu", compute_type="int8")

        with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
            tmp.write(audio_bytes)
            tmp.flush()
            segments, _ = self._whisper_model.transcribe(tmp.name, vad_filter=True)
            return " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()

    def extract_screen_facts(self, image_bytes: bytes) -> str:
        """Extract concise facts/numbers from a foreign Teams screen-share screenshot."""
        if not image_bytes:
            return ""
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if api_key:
            try:
                from google import genai
                from google.genai import types

                client = genai.Client(api_key=api_key)
                resp = client.models.generate_content(
                    model=os.environ.get("GEMINI_VISION_MODEL", "gemini-4-hydrogen-low"),
                    contents=[
                        SCREEN_EXTRACT_PROMPT,
                        types.Part.from_bytes(data=image_bytes, mime_type="image/png"),
                    ],
                )
                txt = (resp.text or "").strip()
                return "" if (not txt or "NO_CONTENT" in txt.upper()) else txt
            except Exception as e:
                print(f"[vision] Gemini API error: {e}")

        # Fallback: local agy CLI reading temporary PNG via read_file tool
        with tempfile.NamedTemporaryFile(suffix=".png", prefix="teams_slide_", delete=False) as tmp:
            tmp.write(image_bytes)
            tmp_path = tmp.name
        try:
            agy_bin = os.environ.get("AGY_BIN") or shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
            prompt = (
                f"Lies das Bild unter {tmp_path} mit read_file.\n\n"
                f"{SCREEN_EXTRACT_PROMPT}"
            )
            res = subprocess.run(
                [
                    agy_bin,
                    "-p",
                    prompt,
                    "--model",
                    os.environ.get("AGY_VISION_MODEL", "gemini-4-hydrogen-low"),
                    "--dangerously-skip-permissions",
                    "--disable-slash-commands",
                    "--print-timeout",
                    "45s",
                ],
                capture_output=True,
                text=True,
                timeout=55,
            )
            txt = (res.stdout or "").strip()
            if not txt or "NO_CONTENT" in txt.upper() or "AGY_ERROR" in txt:
                return ""
            return txt[:800]
        except Exception as e:
            print(f"[vision] agy fallback warn: {e}")
            return ""
        finally:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except Exception:
                pass

    def update_from_transcript(self, new_text: str) -> dict[str, Any]:
        cleaned = (new_text or "").strip()
        if not cleaned:
            return self.state.to_dict()

        self.state.transcript.append(cleaned)
        prompt = self._build_prompt(cleaned)
        raw = self._call_llm(prompt)
        parsed = self._extract_json(raw)
        if parsed:
            self.state.title = str(parsed.get("title") or self.state.title)
            self.state.summary = str(parsed.get("summary") or self.state.summary)

            vt = str(parsed.get("view_type") or "").strip().lower()
            if self.state.forced_view in VALID_VIEWS:
                self.state.view_type = self.state.forced_view
            elif vt in VALID_VIEWS:
                self.state.view_type = vt

            if isinstance(parsed.get("view_data"), dict):
                self.state.view_data = parsed["view_data"]

            if isinstance(parsed.get("slides"), list):
                clean_slides = [s for s in parsed["slides"] if isinstance(s, dict) and str(s.get("type") or "").lower() in VALID_VIEWS][:3]
                if clean_slides:
                    self.state.slides = clean_slides

            if isinstance(parsed.get("node_details"), dict):
                nd = {str(k): v for k, v in parsed["node_details"].items() if isinstance(v, dict)}
                if nd:
                    self.state.node_details = nd

            mermaid = str(parsed.get("mermaid") or "").strip()
            if mermaid.startswith(("flowchart", "graph", "sequenceDiagram")):
                self.state.mermaid = mermaid

            if isinstance(parsed.get("missing_topics"), list):
                self.state.missing_topics = parsed["missing_topics"][:6]
            if isinstance(parsed.get("decisions"), list):
                self.state.decisions = [str(d) for d in parsed["decisions"][:6]]
            self.state.version += 1
        return self.state.to_dict()

    def _build_prompt(self, new_text: str) -> str:
        current = {
            "title": self.state.title,
            "summary": self.state.summary,
            "view_type": self.state.view_type,
            "forced_view": self.state.forced_view,
            "view_data": self.state.view_data,
            "slides": self.state.slides,
            "node_details": self.state.node_details,
            "mermaid": self.state.mermaid,
            "missing_topics": self.state.missing_topics,
            "decisions": self.state.decisions,
        }
        recent_chunks = [t for t in self.state.transcript[-9:] if t != new_text][-8:]
        recent_block = ""
        if recent_chunks:
            joined = "\n- ".join(recent_chunks)[-4000:]
            recent_block = f"LETZTER GESPRÄCHSVERLAUF (Kurzzeit-Kontext):\n- {joined}\n\n"
        return (
            f"{SYSTEM_PROMPT}\n\n"
            f"AKTUELLER STAND:\n{json.dumps(current, ensure_ascii=False, indent=2)}\n\n"
            f"{recent_block}"
            f"NEUER GESPRÄCHSABSCHNITT:\n{new_text}\n"
        )

    def _call_llm(self, prompt: str) -> str:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if api_key:
            from google import genai

            client = genai.Client(api_key=api_key)
            resp = client.models.generate_content(
                model=os.environ.get("GEMINI_MODEL", "gemini-4-neon-medium"),
                contents=prompt,
            )
            return (resp.text or "").strip()

        # Default: local `agy` CLI (0 EUR API cost, tracks exact tokens via --output-format json)
        return self._run_agy_json(
            prompt,
            model=os.environ.get("AGY_MODEL", "gemini-4-neon-medium"),
            timeout_s=100,
        )

    @staticmethod
    def _extract_json(raw: str) -> dict[str, Any] | None:
        if not raw:
            return None
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.I)
        start = raw.find("{")
        end = raw.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None
        try:
            return json.loads(raw[start : end + 1])
        except json.JSONDecodeError:
            return None
