"""Relay of the owner's passkey-signed approval of a batch or a switch on a bridge card (see docs/SIGNED-APPROVAL.md). Pure logic, no web
framework: app.py calls it from /api/freigabe.

The board server signs nothing and holds no key. The approval is a WebAuthn assertion made on the owner's own device over the sha256 of the
payload string. The server checks that the caller is the logged-in owner and that the payload equals what it computes from the card itself
(each mail's hash from the mail the card shows), then stores the assertion (collection `freigaben`, closed to the generic data API) and closes
the card. Whether an approval is genuine is decided by `tafel-verify-freigabe` (root-owned) with the public keys that only root can change."""
import hashlib, json, re, time
from datetime import datetime, timezone

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
NONCE_RE = re.compile(r"^[0-9a-f]{16,64}$")
B64U_RE = re.compile(r"^[A-Za-z0-9_-]{1,4096}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
ARM_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
ASSERTION_KEYS = ("credentialId", "authenticatorData", "clientDataJSON", "signature")
MAX_PAYLOAD = 20000
MAX_SWITCH = 7 * 86400
MAX_LANE = 90 * 86400                         # a send lane's ONE approval lives at most 90 days (Security b, root package 18i)
WS = " \t\n\r"                   # the only characters stripped before hashing (the page strips the same four)


class GrantError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg); self.code, self.msg = code, msg


def mail_hash(to, subject, body, att_sha256s):
    """sha256(to | subject | body | attachments): the same rule in page.html and in the sender."""
    parts = [to.strip(WS).lower(), subject.strip(WS), body.replace("\r\n", "\n").strip(WS), ",".join(sorted(att_sha256s))]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def post_hash(channel, due_at, text):
    """sha256(channel | due_at | text | ""): a post bound to its channel and its time; the same rule in page.html and in the sender."""
    return hashlib.sha256(("\n".join([channel, due_at, text.replace("\r\n", "\n").strip(WS)]) + "\n").encode("utf-8")).hexdigest()


def text_hash(doc):
    """sha256 over the title and the text the card shows."""
    k = doc.get("karte") or {}
    return hashlib.sha256(json.dumps([str(doc.get("thema") or ""), str(k.get("text") or "")], ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def expected(doc):
    """The payload fields that follow from the card (everything but iat, exp, nonce). Raises GrantError(409) for a card that cannot be signed."""
    k = doc.get("karte"); f = k.get("freigabe") if isinstance(k, dict) else None; br = doc.get("bruecke")
    if not isinstance(f, dict) or not isinstance(br, dict) or doc.get("quelle") != "bruecke": raise GrantError(409, "this card does not ask for a signed approval")
    arm = br.get("arm")
    if not isinstance(arm, str) or not ARM_RE.match(arm): raise GrantError(409, "the card names no session")
    p = {"aktion": "freigabe", "v": 1, "arm": arm, "erstellt": str(doc.get("erstellt") or ""), "th": text_hash(doc), "kind": f.get("kind")}
    try:
        if f.get("kind") == "approval" and f.get("batch_kind") == "post":
            items = []
            for x in f["posts"]:
                if not all(isinstance(x[k], str) for k in ("lead", "arm", "text", "channel", "due_at")): raise KeyError
                items.append({"arm": x["arm"], "channel": x["channel"], "due_at": x["due_at"], "hash": post_hash(x["channel"], x["due_at"], x["text"]), "lead": x["lead"]})
            if not 1 <= len(items) <= 2 or not isinstance(f["cap"], int) or isinstance(f["cap"], bool) or not all(isinstance(f[x], str) for x in ("send_day", "changes_line")): raise KeyError
            p.update(items=items, send_day=f["send_day"], cap=f["cap"], changes_line=f["changes_line"], batch_kind="post")
        elif f.get("kind") == "approval":
            items = []
            for m in f["mails"]:
                att = [a["sha256"] for a in m.get("att") or []]
                if not all(isinstance(m[x], str) for x in ("lead", "arm", "to", "subject", "body")) or not all(isinstance(a, str) and HEX64_RE.match(a) for a in att): raise KeyError
                items.append({"arm": m["arm"], "hash": mail_hash(m["to"], m["subject"], m["body"], att), "lead": m["lead"]})
            if not items or not isinstance(f["cap"], int) or isinstance(f["cap"], bool) or not all(isinstance(f[x], str) for x in ("send_day", "changes_line", "batch_kind")): raise KeyError
            p.update(items=items, send_day=f["send_day"], cap=f["cap"], changes_line=f["changes_line"], batch_kind=f["batch_kind"])
        elif f.get("kind") == "switch":
            if not all(isinstance(f[x], str) for x in ("name", "state", "expires")): raise KeyError
            p.update(name=f["name"], state=f["state"], expires=f["expires"])
        elif f.get("kind") == "lane":
            if not (all(isinstance(f[x], str) for x in ("name", "state", "expires", "country", "recipient", "changes_line")) and isinstance(f["templates"], list)
                    and all(isinstance(x, str) and HEX64_RE.match(x) for x in f["templates"]) and isinstance(f["cap"], int) and not isinstance(f["cap"], bool)): raise KeyError
            p.update(name=f["name"], state=f["state"], expires=f["expires"], country=f["country"], recipient=f["recipient"], templates=list(f["templates"]),
                     cap=f["cap"], changes_line=f["changes_line"])
        else: raise KeyError
    except (KeyError, TypeError, AttributeError): raise GrantError(409, "the card's approval block is malformed; it cannot be signed")
    return p


def no_dups(pairs):
    d = dict(pairs)
    if len(d) != len(pairs): raise ValueError("duplicate key")
    return d


def create_grant(*, rid, doc, body, email, allowed, now=None):
    """Returns (grant document, nonce). Raises GrantError(code, message): 403 account, 404 no card, 409 not signable or the payload does not match, 400 malformed."""
    if not email or email.lower() not in allowed: raise GrantError(403, "this account may not approve")
    if not ID_RE.match(rid or ""): raise GrantError(400, "bad card id")
    if not isinstance(doc, dict): raise GrantError(404, "no such card")
    if doc.get("status") != "offen" or doc.get("braucht") != "klick": raise GrantError(409, "this card is not open any more")
    want = expected(doc)
    if not isinstance(body, dict) or not isinstance(body.get("payload"), str) or len(body["payload"]) > MAX_PAYLOAD or not isinstance(body.get("assertion"), dict):
        raise GrantError(400, "payload and assertion are required")
    a = body["assertion"]
    if set(a) != set(ASSERTION_KEYS) or not all(isinstance(a[k], str) and B64U_RE.match(a[k]) for k in ASSERTION_KEYS): raise GrantError(400, "malformed assertion")
    try: p = json.loads(body["payload"], object_pairs_hook=no_dups)
    except Exception: raise GrantError(400, "malformed payload")
    now = int(now if now is not None else time.time())
    if not isinstance(p, dict) or p.get("id") != rid or {k: v for k, v in p.items() if k not in ("id", "iat", "exp", "nonce")} != want:
        raise GrantError(409, "the card changed since you read it; reload and read it again")
    if (not isinstance(p.get("iat"), int) or not isinstance(p.get("exp"), int) or isinstance(p["iat"], bool) or isinstance(p["exp"], bool) or abs(p["iat"] - now) > 60
            or not (0 < p["exp"] - p["iat"] <= 300) or p["exp"] < now or not NONCE_RE.match(str(p.get("nonce") or ""))):
        raise GrantError(400, "the approval is not valid right now (clock or validity)")
    if want["kind"] in ("switch", "lane"):
        try: until = datetime.strptime(want["expires"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        except ValueError: raise GrantError(409, f"the {want['kind']} has no valid end time")
        limit, words = (MAX_SWITCH, "7 days") if want["kind"] == "switch" else (MAX_LANE, "90 days")
        if not (now < until <= now + limit): raise GrantError(409, f"the {want['kind']}'s end time is past or more than {words} away")
    return {"payload": body["payload"], "assertion": a, "report": rid, "kind": want["kind"], "arm": want["arm"], "status": "signed",
            "erstellt": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}, p["nonce"]
