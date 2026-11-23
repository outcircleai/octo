"""Relay of the owner's passkey approval for the run button (see exec/README.md). Pure logic, no web framework: app.py calls it from
/api/exec/grant.

The board server does NOT sign anything and holds no key for this: the approval is a WebAuthn assertion made on the owner's own device
(Face ID or fingerprint) over the hash of the payload below. The server only checks that the caller is the logged-in owner, that the
report is open and approved by the execution service, and that the payload matches the report; then it stores the grant for the service
on the owner's machine, which verifies the passkey signature with a public key that only root can change."""
import hashlib, json, re, time
from datetime import datetime, timezone

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
B64U_RE = re.compile(r"^[A-Za-z0-9_-]{1,4096}$")
NONCE_RE = re.compile(r"^[0-9a-f]{16,64}$")
ASSERTION_KEYS = ("credentialId", "authenticatorData", "clientDataJSON", "signature")


class GrantError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg); self.code, self.msg = code, msg


def command_text(argv):
    """The command line as the page shows it: arguments that are not plain are quoted (same rule as cmdText in page.html)."""
    return " ".join(a if re.fullmatch(r"[A-Za-z0-9_@%+=:,./-]+", a) else json.dumps(a, ensure_ascii=False) for a in argv)


def create_grant(*, rid, doc, body, email, allowed, now=None):
    """Returns (grant document to store, nonce). Raises GrantError(code, message): 403 account, 404 no report, 409 not allowed or the
    payload does not match the report, 400 malformed."""
    if not email or email.lower() not in allowed: raise GrantError(403, "this account may not run scripts")
    if not ID_RE.match(rid or ""): raise GrantError(400, "bad report id")
    if not isinstance(doc, dict): raise GrantError(404, "no such report")
    if doc.get("status") not in (None, "offen"): raise GrantError(409, "this report is not open any more")
    ex = doc.get("ausfuehren")
    if not isinstance(ex, dict) or not isinstance(ex.get("argv"), list): raise GrantError(409, "this report has no command")
    if ex.get("status") in ("angefordert", "laeuft"): raise GrantError(409, "already requested or running")
    if ex.get("status") in ("ok", "fehler", "zeitlimit", "abgebrochen"): raise GrantError(409, "this report was already run; ask for a new report to run it again")
    nv = doc.get("nicht_vor")          # rollout 2, D3: a card with a window runs only from its time on (the page shows no button before)
    if nv is not None:
        try: t_nv = datetime.strptime(str(nv), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        except ValueError: raise GrantError(409, "this report's time window cannot be read")
        if (now if now is not None else time.time()) < t_nv: raise GrantError(409, "this report may run only from " + str(nv) + " on")
    if ex.get("erlaubt") is not True or not SHA_RE.match(str(ex.get("sha256") or "")) or not isinstance(ex.get("vorschau"), str):
        raise GrantError(409, "the execution service has not approved this command")
    if not isinstance(body, dict) or not isinstance(body.get("payload"), str) or not isinstance(body.get("assertion"), dict):
        raise GrantError(400, "payload and assertion are required")
    a = body["assertion"]
    if set(a) != set(ASSERTION_KEYS) or not all(isinstance(a[k], str) and B64U_RE.match(a[k]) for k in ASSERTION_KEYS):
        raise GrantError(400, "malformed assertion")
    try: p = json.loads(body["payload"])
    except Exception: raise GrantError(400, "malformed payload")
    now = int(now if now is not None else time.time())
    pv = hashlib.sha256(ex["vorschau"].encode("utf-8")).hexdigest()
    if (not isinstance(p, dict) or p.get("v") != 2 or p.get("id") != rid or p.get("argv") != ex["argv"] or p.get("sha256") != ex["sha256"] or p.get("pv") != pv):
        raise GrantError(409, "the command, the script or the text shown changed since you read it; reload and read it again")
    if (not isinstance(p.get("iat"), int) or not isinstance(p.get("exp"), int) or abs(p["iat"] - now) > 60 or not (0 < p["exp"] - p["iat"] <= 300)
            or p["exp"] < now or not NONCE_RE.match(str(p.get("nonce") or ""))):
        raise GrantError(400, "the approval is not valid right now (clock or validity)")
    grant = {"payload": body["payload"], "assertion": a, "status": "granted", "report": rid,
             "erstellt": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    return grant, p["nonce"]


def same_origin(origin, forwarded_proto, scheme, host):
    """The browser's Origin header must be the board's own public address. Behind Cloud Run the app itself sees plain http; the public
    scheme is in X-Forwarded-Proto."""
    public = (forwarded_proto or scheme or "").split(",")[0].strip()
    return bool(origin) and origin.rstrip("/") == f"{public}://{host}"
