"""The owner's actions from the target picture's views (Zielbild 2026-11-16), relayed by /api/aktion. Pure checks, no database here:
handle() returns (status code, answer, doc for owner_aktionen/<id> or None, update for meldungen/<karte> or None). Security's musts of 11-16:
  - only the owner's login, only the board's own Origin (same_origin), a body-size cap and a rate limit per login;
  - only down or proposing actions here: take back (to Schatten or to the owner), into the handover (more control), accelerate (only when
    Octo offers; the core keeps the floor), "nicht mehr fragen" (a proposal, it changes nothing itself), a raise REQUEST (the core makes a
    card the owner signs; nothing is raised here), and the verdict on a judge card (with the owner's edited text: it reaches the arm as data);
  - every action is recorded once (owner_aktionen/<id>, writer "owner", with its reason); the core turns it into one event."""
import re
import uuid

MAX_BODY = 16_384
RATE_N, RATE_S = 20, 60
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
KARTE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
FALLART = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
FALL = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")
HASH = re.compile(r"^[0-9a-f]{16}$")
AUFGABE_AKTIONEN = {"zurueck_schatten", "zurueck_bei_dir", "in_uebergabe", "beschleunigen", "weitergeben", "probe_ueberspringen", "pausieren", "einschalten", "lassen"}
TEXT = {"zurueck_schatten": "Sent: it comes back to the shadow from the next run.", "zurueck_bei_dir": "Sent: it comes back to you from the next run.",
        "in_uebergabe": "Sent: it goes into the handover with its next case.", "beschleunigen": "Sent: Octo offers the next stage after fewer verdicts.",
        "weitergeben": "Sent: Octo creates the card; it appears under To sign.", "probe_ueberspringen": "Sent: Octo creates the card; it appears under To sign.",
        "nicht_mehr_fragen": "Proposal noted. Octo prepares it.", "fall": "Sent.", "pausieren": "Sent: from its next start it does not run until you switch it on.",
        "einschalten": "Sent: it runs again from its next start; what goes outside still needs your switch and batch.",
        "lassen": "Noted: keep as it is.", "rueckblick": "Sent: each case counts once."}
HIDDEN = set("‎‏‪‫‬‭‮⁦⁧⁨⁩﻿")


def text(v, n):
    if not isinstance(v, str): return ""
    return "".join(ch for ch in v if ch == "\n" or (ch.isprintable() and ch not in HIDDEN)).strip()[:n]


class Rate:
    """At most RATE_N actions per RATE_S seconds per login (per instance: a second Cloud Run instance has its own count)."""
    def __init__(self): self.seen = {}
    def ok(self, who, now):
        xs = [t for t in self.seen.get(who, []) if now - t < RATE_S]
        if len(xs) >= RATE_N: self.seen[who] = xs; return False
        xs.append(now); self.seen[who] = xs; return True


def same_origin(origin, forwarded_proto, scheme, host):
    public = (forwarded_proto or scheme or "").split(",")[0].strip()
    return bool(origin) and origin.rstrip("/") == f"{public}://{host}"


def handle(email, allowed, origin, forwarded_proto, scheme, host, length, is_json, body, now_ts, now_iso, rate, card=None):
    """card: the meldungen document the action names (for "fall"), as the route read it, or None."""
    if not email or email.lower() not in allowed: return 401, {"error": "unauthenticated"}, None, None
    if not same_origin(origin, forwarded_proto, scheme, host): return 403, {"error": "wrong origin"}, None, None
    if length is None or length > MAX_BODY: return 413, {"error": "too large"}, None, None
    if not is_json or not isinstance(body, dict): return 415, {"error": "application/json required"}, None, None
    if not rate.ok(email.lower(), now_ts): return 429, {"error": "too many actions, wait a minute"}, None, None
    a = body.get("aktion"); aid = "o-" + now_iso[:19].replace(":", "").replace("-", "") + "-" + uuid.uuid4().hex[:8]
    doc = {"aktion": a, "von": email.lower(), "erstellt": now_iso, "status": "neu", "schreiber": "owner"}
    if a in AUFGABE_AKTIONEN:
        if not (isinstance(body.get("aufgabe"), str) and SLUG.match(body["aufgabe"])): return 400, {"error": "no Aufgabe"}, None, None
        doc.update(aufgabe=body["aufgabe"], grund=text(body.get("grund"), 300) or None)
        return 200, {"ok": True, "text": TEXT[a], "id": aid}, (aid, doc), None
    if a == "nicht_mehr_fragen":
        k, v = body.get("karte"), text(body.get("vorschlag"), 300)
        if not (isinstance(k, str) and KARTE.match(k)) or not v: return 400, {"error": "card and proposal needed"}, None, None
        doc.update(karte=k, vorschlag=v, titel=text(body.get("titel"), 200) or None)
        return 200, {"ok": True, "text": TEXT[a], "id": aid}, (aid, doc), None
    if a == "fall":
        k, ans = body.get("karte"), body.get("antwort")
        if not (isinstance(k, str) and KARTE.match(k)) or ans not in ("ja", "geaendert", "nein"): return 400, {"error": "card and answer needed"}, None, None
        kk = card.get("karte") if isinstance(card, dict) and isinstance(card.get("karte"), dict) else {}
        if not isinstance(card, dict) or card.get("status") != "offen": return 409, {"error": "this card is not open"}, None, None
        if (kk.get("art") or card.get("art")) != "judge": return 409, {"error": "not a judge card"}, None, None
        neu, grund = text(body.get("text"), 4000), text(body.get("grund"), 1000)
        if ans == "nein" and not grund: return 400, {"error": "write one sentence why (Nein)"}, None, None
        if ans == "geaendert" and (not neu or neu == text(kk.get("text") or card.get("vorschlag") or "", 4000)): return 400, {"error": "the text is unchanged"}, None, None
        upd = {"status": "erledigt", "ergebnis": "skip" if ans == "nein" else "approve", "entschieden": now_iso, "von_brain_gelesen": False}
        if ans == "geaendert": upd["text_neu"] = neu
        if grund: upd["notiz"] = grund
        doc.update(karte=k, antwort=ans, aufgabe=kk.get("job_id") if isinstance(kk.get("job_id"), str) and SLUG.match(kk["job_id"]) else None, geaendert=ans == "geaendert", grund_da=bool(grund))
        return 200, {"ok": True, "text": TEXT[a], "id": aid}, (aid, doc), upd
    if a == "rueckblick":          # trust v2: the owner's one pass over an Aufgabe's look-back; the core checks it against the Rolle's file
        au, fa, h, xs = body.get("aufgabe"), body.get("fallart"), body.get("hash"), body.get("antworten")
        if not (isinstance(au, str) and SLUG.match(au) and isinstance(fa, str) and FALLART.match(fa) and isinstance(h, str) and HASH.match(h)
                and isinstance(xs, list) and 1 <= len(xs) <= 20): return 400, {"error": "Aufgabe, kind, what you saw and 1-20 answers needed"}, None, None
        out, ids = [], set()
        for x in xs:
            if not (isinstance(x, dict) and isinstance(x.get("fall_id"), str) and FALL.match(x["fall_id"]) and x["fall_id"] not in ids and x.get("antwort") in ("ja", "nein")):
                return 400, {"error": "an answer does not fit"}, None, None
            w = text(x.get("warum"), 60)
            if x["antwort"] == "nein" and not w: return 400, {"error": "write one word why (Nein)"}, None, None
            ids.add(x["fall_id"]); out.append({"fall_id": x["fall_id"], "antwort": x["antwort"], **({"warum": w} if w else {})})
        doc.update(aufgabe=au, fallart=fa, hash=h, antworten=out)
        return 200, {"ok": True, "text": TEXT[a], "id": aid}, (aid, doc), None
    return 400, {"error": "unknown action"}, None, None
