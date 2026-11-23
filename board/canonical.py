"""One public address for the board. When the configuration names it (key `url`, passed to the service as CANONICAL_URL), a browser that
arrives on any other host (for example the old *.run.app address) is sent to the same path on the official address with a 308.
Pure logic, no web framework: app.py calls it from a before_request hook."""
import re
from urllib.parse import urlsplit

URL_RE = re.compile(r"^https://[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")


def parse(url):
    """The official address as `https://host` or "" (not set, or not a plain https host: then there is no redirect, never a surprise)."""
    url = (url or "").strip().rstrip("/")
    return url if URL_RE.match(url) else ""


def redirect_target(canon, host, method, full_path):
    """Where to send the request, or None. Only GET and HEAD are redirected (a write to the old address is never silently replayed).
    The path always starts with `/` and is appended to the fixed address, so the target can never leave it."""
    if not canon or method not in ("GET", "HEAD"): return None
    h = (host or "").lower()
    if h.endswith(":443"): h = h[:-4]      # a Host with the default port is still the same host (else it would redirect to itself)
    if h == urlsplit(canon).netloc: return None
    path = full_path if (full_path or "").startswith("/") else "/" + (full_path or "")
    return canon + path.rstrip("?")
