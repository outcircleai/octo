"""Relay of the owner's passkey-signed "Ja" on a level-2 card (see docs/SIGNED-YES.md). Pure logic, no web framework: app.py calls it from /api/ja.

The board server signs nothing and holds no key: the approval is a WebAuthn assertion made on the owner's own device over the hash of the payload below.
The server only checks that the caller is the logged-in owner and that the payload matches the card, then stores the assertion (collection `ja_grants`, closed to
the generic data API) and marks the card "ja". Whether a "ja" is genuine is decided later by `tafel-verify-ja` (root-owned): it re-verifies the stored assertion with the
public keys that only root can change. A "ja" written by anyone else has no valid assertion and is never verified."""
import hashlib, json, re, time
from datetime import datetime, timezone

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
NONCE_RE = re.compile(r"^[0-9a-f]{16,64}$")
B64U_RE = re.compile(r"^[A-Za-z0-9_-]{1,4096}$")
ASSERTION_KEYS = ("credentialId", "authenticatorData", "clientDataJSON", "signature")
FIELDS = ("arm", "thema", "vorschlag", "risiko", "rueckweg", "details", "bis", "befehl")
EXTRA = ("stufe_aktion", "job_id", "kind")      # signed too when the card has any of them (a release or take-back card); old cards keep their hash     # every text the card shows the owner; changing one after the signature voids it
# "Start the path" (the owner 2026-11-13; Security's view 2026-11-13, M1-M4): a signed card that ASKS to start the work behind one blocker
# of one job. It applies nothing; Brain routes it to the owner. The server signs it only when every field has the fixed form below.
START_KINDS = ("build",)                                      # startable kinds (v1: work an arm has to build); a fixed list, never from the card
JOB_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,39}$")
OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 &._-]{0,39}$")
REF_RE = re.compile(r"^(changes\.md:[1-9][0-9]{0,5}:[0-9a-f]{12}|(ceo/proposals|octo/packages)/(?!.*\.\.)[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+){0,6})$")   # Security M3: the closed form
START_DETAILS_RE = re.compile(r"^action: start-path \| job: (?P<job>[a-z0-9-]+) \| kind: (?P<kind>[a-z]+) \| ref: (?P<ref>\S+) \| owner: (?P<owner>[^|]+) \| "
                              r"Brain routes it to the owner; nothing is applied by this card\.$")


def check_start_path(doc):
    """Raises GrantError(409) unless a start-path card has exactly the fixed form (Security M1, M3, M4)."""
    m = START_DETAILS_RE.match(str(doc.get("details") or ""))
    if not m: raise GrantError(409, "a start-path card must carry its fixed details line")
    if m["kind"] not in START_KINDS or doc.get("kind") != m["kind"]: raise GrantError(409, "this kind of blocker cannot be started from the board")
    if not JOB_RE.match(m["job"]) or doc.get("job_id") != m["job"]: raise GrantError(409, "the card names no valid job")
    if not REF_RE.match(m["ref"]): raise GrantError(409, "the reference is not a changes.md line or a proposal or package path")
    if not OWNER_RE.match(m["owner"].strip()): raise GrantError(409, "the card names no valid owner")
    if not str(doc.get("thema") or "").startswith("The owner asked to start the path: "): raise GrantError(409, "a start-path card says it is a request to start, never an OK")


REFUSED = ("karte", "ausfuehren")        # cards with their own flows (text cards, run cards) cannot be signed this way: the hash could not cover what they show


class GrantError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg); self.code, self.msg = code, msg


def vorschlag_hash(doc):
    """sha256 over the texts the owner read (same rule in page.html and tafel-verify-ja). A shown field that is not a text makes the card unsignable."""
    vals = []
    extra = EXTRA if any(doc.get(k) is not None for k in EXTRA) else ()      # a stage card's action, job and kind (Security, step 4); absent = old hash
    for k in FIELDS + extra:
        v = doc.get(k)
        if v is not None and not isinstance(v, str): raise GrantError(409, f"the card field {k} is not text; it cannot be signed")
        vals.append(v or "")
    return hashlib.sha256(json.dumps(vals, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def create_grant(*, rid, doc, body, email, allowed, now=None):
    """Returns (grant document, nonce). Raises GrantError(code, message): 403 account, 404 no card, 409 not signable or the payload does not match, 400 malformed."""
    if not email or email.lower() not in allowed: raise GrantError(403, "this account may not approve")
    if not ID_RE.match(rid or ""): raise GrantError(400, "bad card id")
    if not isinstance(doc, dict): raise GrantError(404, "no such card")
    if doc.get("signiert") is not True: raise GrantError(409, "this card does not ask for a signed approval")
    if doc.get("status") not in (None, "offen") or doc.get("braucht") != "klick": raise GrantError(409, "this card is not open any more")
    if any(doc.get(k) for k in REFUSED): raise GrantError(409, "a text card or a run card cannot be signed this way")
    if doc.get("stufe_aktion") == "start-path": check_start_path(doc)
    if not isinstance(body, dict) or not isinstance(body.get("payload"), str) or not isinstance(body.get("assertion"), dict): raise GrantError(400, "payload and assertion are required")
    a = body["assertion"]
    if set(a) != set(ASSERTION_KEYS) or not all(isinstance(a[k], str) and B64U_RE.match(a[k]) for k in ASSERTION_KEYS): raise GrantError(400, "malformed assertion")
    try: p = json.loads(body["payload"])
    except Exception: raise GrantError(400, "malformed payload")
    now = int(now if now is not None else time.time())
    if (not isinstance(p, dict) or p.get("v") != 3 or p.get("aktion") != "ja" or p.get("id") != rid or p.get("vh") != vorschlag_hash(doc)
            or p.get("erstellt") != str(doc.get("erstellt") or "")):
        raise GrantError(409, "the card changed since you read it; reload and read it again")
    if (not isinstance(p.get("iat"), int) or not isinstance(p.get("exp"), int) or abs(p["iat"] - now) > 60 or not (0 < p["exp"] - p["iat"] <= 300)
            or p["exp"] < now or not NONCE_RE.match(str(p.get("nonce") or ""))):
        raise GrantError(400, "the approval is not valid right now (clock or validity)")
    return {"payload": body["payload"], "assertion": a, "report": rid, "status": "signed",
            "erstellt": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}, p["nonce"]
