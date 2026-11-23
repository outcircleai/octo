"""The relay for the owner's answer to a signed core Karte (octo.karte/1 in karten/<id>, from bin/octo-stufe through bin/octo-card).
It signs nothing and verifies no signature: bin/octo-verify (root) and the gate decide whether a Freigabe is genuine. It only checks the
shape, so the board never stores what can never verify, and it never overwrites: an answered Karte and an existing Freigabe stay as they are.
create(karte_id, doc, body, now) -> (freigabe doc or None, the Karte's antwort); raises GrantError(code, msg).
  body {"antwort": "nein"}                                      the answer only (no signature needed to say no)
  body {"antwort": "ja", "payload": "<canonical JSON>", "assertion": {credentialId, authenticatorData, clientDataJSON, signature}}
  The payload is v 4 (aktion freigabe), for THIS Karte (id, erstellt, wirkung, payload_sha256), with freigabe_id "<karte id>-<12 hex>", in
  canonical form (sorted keys, no spaces), signed within 5 minutes of its iat."""
import json, re

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,79}$")
B64U = re.compile(r"^[A-Za-z0-9_-]{1,4096}$")
KEYS = {"v", "aktion", "freigabe_id", "karte_id", "erstellt", "felder_sha256", "wirkung", "payload_sha256", "iat", "exp", "nonce"}


class GrantError(Exception):
    def __init__(self, code, msg): super().__init__(msg); self.code, self.msg = code, msg


def canonical(p): return json.dumps(p, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def create(karte_id, doc, body, now):
    if not ID_RE.match(karte_id or "") or not isinstance(doc, dict): raise GrantError(404, "no such card")
    if doc.get("signiert") is not True: raise GrantError(400, "this card is not signed")
    if doc.get("antwort") is not None: raise GrantError(409, "this card is answered already")
    if not isinstance(body, dict): raise GrantError(400, "bad request")
    stamp = now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    if body.get("antwort") == "nein": return None, {"antwort": "nein", "beantwortet": stamp}
    if body.get("antwort") != "ja": raise GrantError(400, "the answer is ja or nein")
    ps, a = body.get("payload"), body.get("assertion")
    try: p = json.loads(ps) if isinstance(ps, str) and len(ps) <= 4000 else None
    except ValueError: p = None
    if not isinstance(p, dict) or set(p) != KEYS or canonical(p) != ps: raise GrantError(400, "the payload is not a canonical Freigabe")
    fid = p["freigabe_id"]
    if p["v"] != 4 or p["aktion"] != "freigabe" or p["karte_id"] != karte_id or not (isinstance(fid, str) and re.fullmatch(re.escape(karte_id) + r"-[0-9a-f]{12}", fid)):
        raise GrantError(400, "the payload is not for this card")
    if p["erstellt"] != doc.get("erstellt") or p["wirkung"] != doc.get("wirkung") or p["payload_sha256"] != doc.get("payload_sha256"): raise GrantError(400, "the payload differs from the card")
    if not (isinstance(p["iat"], int) and isinstance(p["exp"], int) and 0 < p["exp"] - p["iat"] <= 300 and abs(p["iat"] - int(now.timestamp())) <= 300):
        raise GrantError(400, "the signing time is not now")
    if not (isinstance(a, dict) and set(a) == {"credentialId", "authenticatorData", "clientDataJSON", "signature"} and all(isinstance(v, str) and B64U.match(v) for v in a.values())):
        raise GrantError(400, "the assertion is not complete")
    return {"karte_id": karte_id, "payload": ps, "assertion": a, "erstellt": stamp}, {"antwort": "ja", "freigabe_id": fid, "beantwortet": stamp}
