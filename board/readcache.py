"""A short-lived cache for the page's polling reads (GET /api/c/... and /api/d/...).
The page asks for every collection every few seconds; each answer used to be a full Firestore read of all its documents, for every open page.
Here the answer is kept for a few seconds (longer for what rarely changes) and shared by all pages; any write through the board's own API
(page, signed Yes, run grants, uploads, push) clears everything, so the owner's own action shows at once. Changes written by Brain's tools directly
into the database show after at most the TTL below. Per instance and in memory only; nothing is stored anywhere."""
import hashlib
import threading
import time

# seconds, by collection (board cost 2026-11-13 / 2026-11-29: reads follow these lifetimes, not the number of polls)
LIST_TTL = {"meldungen": 60, "chat": 20, "arms": 120, "kennzahlen": 600, "regeln": 600, "links": 600}
DOC_TTL = {"system/brain": 30, "system/update_status": 5}
DEFAULT_LIST, DEFAULT_DOC, DEFAULT_SYSTEM = 30, 15, 120
MAX_ENTRIES = 200


def ttl_for(path):
    """path as in the URL: 'c/<collection>/...' or 'd/<collection>/<doc>/...' (what follows /api/)."""
    kind, _, rest = path.partition("/")
    first = rest.split("/", 1)[0]
    if kind == "c": return LIST_TTL.get(first, DEFAULT_LIST)
    if kind == "d":
        if first == "chat": return 0
        for k, v in DOC_TTL.items():
            if rest == k: return v
        return DEFAULT_SYSTEM if first == "system" else DEFAULT_DOC
    return 0


class ReadCache:
    def __init__(self, clock=time.monotonic):
        self.clock, self.lock, self.data = clock, threading.Lock(), {}

    def get(self, key):
        with self.lock:
            e = self.data.get(key)
            if e and e[0] > self.clock(): return e[1]
            self.data.pop(key, None)
            return None

    def put(self, key, value, ttl):
        if ttl <= 0: return
        with self.lock:
            if len(self.data) >= MAX_ENTRIES: self.data.clear()
            self.data[key] = (self.clock() + ttl, value)

    def clear(self):
        with self.lock: self.data.clear()


def etag_of(body):
    """A strong ETag for an answer's bytes: the page sends it back (If-None-Match) and gets a bodiless 304 while nothing changed."""
    return '"' + hashlib.sha256(body).hexdigest()[:32] + '"'


def etag_matches(header, etag):
    """True when the If-None-Match header names this ETag (a proxy may have made it weak: W/"...")."""
    return any(t.strip().removeprefix("W/") == etag for t in (header or "").split(","))


class OpenFirst:
    """The cards list for the page: the open cards are read often, the whole collection seldom.
    The page polls the list every few seconds. Reading every card each time costs one database read per card, and the collection only grows.
    Here the whole collection is read at most every `full_ttl` seconds; in between only the open cards are read (a small query, every
    `open_ttl` seconds) and put in place of their older copies. When the set of open cards differs from the one in the last full read (a
    card was added or closed), the whole collection is read again at once, so a new or a closed card shows as fast as before. What can be
    late by up to `full_ttl`: a change to an already closed card that did not go through the board's own API (which clears this)."""
    def __init__(self, clock=time.monotonic, open_ttl=20, full_ttl=1800):
        self.clock, self.open_ttl, self.full_ttl, self.lock = clock, open_ttl, full_ttl, threading.Lock()
        self.clear()

    def clear(self):
        with self.lock: self.docs, self.open_ids, self.open_until, self.full_until, self.packed = None, frozenset(), 0, 0, None

    def _full(self, read_all, now):
        self.docs = list(read_all())
        self.open_ids = frozenset(d["id"] for d in self.docs if (d.get("data") or {}).get("status") == "offen")
        self.open_until, self.full_until, self.packed = now + self.open_ttl, now + self.full_ttl, None

    def get(self, read_open, read_all):
        """read_open() -> the open cards, read_all() -> all cards, each a list of {"id", "data"}. Returns the list to send."""
        with self.lock:
            now = self.clock()
            if self.docs is None or now >= self.full_until: self._full(read_all, now)
            elif now >= self.open_until:
                fresh = list(read_open())
                if frozenset(d["id"] for d in fresh) != self.open_ids: self._full(read_all, now)
                else:
                    by = {d["id"]: d for d in fresh}
                    new = [by.get(d["id"], d) for d in self.docs]
                    if new != self.docs: self.docs, self.packed = new, None
                    self.open_until = now + self.open_ttl
            return self.docs

    def body(self, read_open, read_all, dump):
        """(bytes, etag) of the answer; the bytes are built once per change of the list, not per poll."""
        docs = self.get(read_open, read_all)
        with self.lock:
            if self.packed is None or self.packed[0] is not docs:
                b = dump(docs); self.packed = (docs, b, etag_of(b))
            return self.packed[1], self.packed[2]
