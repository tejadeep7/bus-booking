#!/usr/bin/env python3
"""Seat-booking backend: holds, idempotent confirm, no oversell.  Stdlib only (sqlite3).

Inventory invariant (G1) is enforced by the database:
  * events.remaining has CHECK (remaining >= 0 AND remaining <= capacity)
  * every claim is a single conditional statement:
        UPDATE events SET remaining = remaining - :n WHERE id = :id AND remaining >= :n
    executed inside BEGIN IMMEDIATE (SQLite's write lock), so two writers can never interleave.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("parkpass")

ROOT = os.path.dirname(os.path.abspath(__file__))
PROFILE_KEY = os.environ.get("APP_PROFILE", "wonderla").lower()
DB_PATH = os.environ.get("DB_PATH", os.path.join(ROOT, "booking.db"))
HOLD_TTL = int(os.environ.get("HOLD_TTL", "120"))
MAX_SEATS = int(os.environ.get("MAX_SEATS_PER_HOLD", "10"))
SESSION_TTL = 7 * 86400
SWEEP_EVERY = 2.0

# One engine, three themed apps. Only labels, look and seed data differ; the inventory logic is shared.
PROFILES = {
    "wonderla": {
        "brand": "ParkPass Hyderabad", "emoji": "🎢", "accent": "#0b7ea5", "accent2": "#ff7a1a", "hero": "/hero.svg",
        "title": "Book your park day", "tagline": "Tickets are held for a short time while you confirm.",
        "event": "event", "seat": "ticket", "seats": "tickets", "venue": "Hyderabad", "date_label": "Date",
        "seed": [("Hyderabad Park - General Day Pass", "Hyderabad", "2026-12-12 10:00", 500),
                 ("Water Rides Combo - Weekend", "Hyderabad", "2026-12-13 10:00", 120),
                 ("Last-Seats Test (5 tickets)", "Hyderabad", "2026-12-14 10:00", 5)],
    },
    "bus": {
        "brand": "RoadRunner Bus Booking", "emoji": "🚌", "accent": "#1b7f79", "accent2": "#f2a413", "hero": "/hero-bus.svg",
        "title": "Book your seat", "tagline": "Seats are held for a short time while you confirm.",
        "event": "trip", "seat": "seat", "seats": "seats", "venue": "Hyderabad (MGBS)", "date_label": "Departure",
        "seed": [("Hyderabad to Bengaluru - AC Sleeper", "Hyderabad (MGBS)", "2026-12-12 22:30", 30),
                 ("Hyderabad to Chennai - AC Seater", "Hyderabad (MGBS)", "2026-12-12 21:00", 40),
                 ("Guntakal to Hyderabad - Super Luxury", "Guntakal", "2026-12-13 20:00", 40),
                 ("Last-Seats Test (4 seats)", "Hyderabad (MGBS)", "2026-12-14 19:00", 4)],
    },
    "movie": {
        "brand": "CineHold Movie Tickets", "emoji": "🎬", "accent": "#5b2a86", "accent2": "#e5384d", "hero": "/hero-movie.svg",
        "title": "Book your show", "tagline": "Seats are held for a short time while you confirm.",
        "event": "show", "seat": "seat", "seats": "seats", "venue": "Hyderabad", "date_label": "Show time",
        "seed": [("Evening Show - Screen 1", "Prasads Multiplex", "2026-12-12 19:30", 120),
                 ("Late Night Show - Screen 3", "AMB Cinemas", "2026-12-12 22:00", 90),
                 ("Matinee - Screen 2", "PVR Inorbit", "2026-12-13 16:15", 60),
                 ("Last-Seats Test (5 seats)", "Prasads Multiplex", "2026-12-14 21:00", 5)],
    },
}
if PROFILE_KEY not in PROFILES:
    raise SystemExit("APP_PROFILE must be one of: " + ", ".join(sorted(PROFILES)))
PROFILE = PROFILES[PROFILE_KEY]

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  pw_hash BLOB NOT NULL, salt BLOB NOT NULL,
  role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('user','organiser')),
  created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
  token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, venue TEXT, starts_at TEXT,
  capacity INTEGER NOT NULL CHECK(capacity > 0),
  remaining INTEGER NOT NULL,
  created_by INTEGER NOT NULL REFERENCES users(id), created_at REAL NOT NULL,
  CHECK(remaining >= 0 AND remaining <= capacity));
CREATE TABLE IF NOT EXISTS holds(
  id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL REFERENCES events(id),
  user_id INTEGER NOT NULL REFERENCES users(id),
  seats INTEGER NOT NULL CHECK(seats > 0),
  status TEXT NOT NULL CHECK(status IN ('active','confirmed','cancelled','expired')),
  expires_at REAL NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS holds_sweep ON holds(status, expires_at);
CREATE INDEX IF NOT EXISTS holds_user ON holds(user_id);
CREATE TABLE IF NOT EXISTS bookings(
  id INTEGER PRIMARY KEY, hold_id INTEGER NOT NULL UNIQUE REFERENCES holds(id),
  event_id INTEGER NOT NULL REFERENCES events(id), user_id INTEGER NOT NULL REFERENCES users(id),
  seats INTEGER NOT NULL CHECK(seats > 0),
  status TEXT NOT NULL CHECK(status IN ('confirmed','cancelled')),
  idem_key TEXT NOT NULL, created_at REAL NOT NULL,
  UNIQUE(user_id, idem_key));
CREATE INDEX IF NOT EXISTS bookings_user ON bookings(user_id);
"""


class ApiError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status, self.msg = status, msg


def connect():
    db = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=30000")
    db.execute("PRAGMA foreign_keys=ON")
    return db


def init_db():
    db = connect()
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    db.close()


@contextmanager
def tx(db):
    db.execute("BEGIN IMMEDIATE")  # take the write lock up-front: serialises all inventory changes
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------- inventory
def expire_lapsed(db, event_id=None):
    """Move lapsed active holds to 'expired' and give their seats back. Call inside tx()."""
    now = time.time()
    q = "SELECT id, event_id, seats FROM holds WHERE status='active' AND expires_at <= ?"
    args = [now]
    if event_id is not None:
        q += " AND event_id = ?"
        args.append(event_id)
    n = 0
    for r in db.execute(q, args).fetchall():
        cur = db.execute("UPDATE holds SET status='expired' WHERE id=? AND status='active'", (r["id"],))
        if cur.rowcount:
            db.execute("UPDATE events SET remaining = remaining + ? WHERE id=?", (r["seats"], r["event_id"]))
            n += 1
    return n


EVENT_SQL = """
SELECT e.*,
  COALESCE((SELECT SUM(seats) FROM holds h WHERE h.event_id=e.id AND h.status='active' AND h.expires_at > :t),0) AS active_holds,
  COALESCE((SELECT SUM(seats) FROM bookings b WHERE b.event_id=e.id AND b.status='confirmed'),0) AS confirmed
FROM events e
"""


def event_json(r):
    return {
        "id": r["id"], "name": r["name"], "venue": r["venue"], "starts_at": r["starts_at"],
        "capacity": r["capacity"], "active_holds": r["active_holds"], "confirmed": r["confirmed"],
        "available": r["capacity"] - r["active_holds"] - r["confirmed"],
    }


def hold_json(r, t):
    status = r["status"]
    if status == "active" and r["expires_at"] <= t:
        status = "expired"  # lazily reported even before the sweeper runs
    d = {"id": r["id"], "event_id": r["event_id"], "seats": r["seats"], "status": status,
         "expires_at": r["expires_at"], "created_at": r["created_at"],
         "seconds_left": round(max(0.0, r["expires_at"] - t), 1) if status == "active" else 0}
    if "event_name" in r.keys():
        d["event_name"] = r["event_name"]
    return d


def booking_json(r):
    d = {"id": r["id"], "hold_id": r["hold_id"], "event_id": r["event_id"], "seats": r["seats"],
         "status": r["status"], "created_at": r["created_at"]}
    if "event_name" in r.keys():
        d["event_name"] = r["event_name"]
    return d


# ---------------------------------------------------------------- auth
def hash_pw(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 120_000)


def new_session(db, user_id):
    tok = secrets.token_urlsafe(32)
    db.execute("INSERT INTO sessions(token,user_id,expires_at) VALUES(?,?,?)", (tok, user_id, time.time() + SESSION_TTL))
    return tok


def auth_user(db, headers):
    h = headers.get("Authorization", "")
    if not h.startswith("Bearer "):
        return None
    return db.execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=? AND s.expires_at>?",
        (h[7:], time.time())).fetchone()


def user_json(u):
    return {"id": u["id"], "email": u["email"], "name": u["name"], "role": u["role"]}


# ---------------------------------------------------------------- routes
ROUTES = []


def route(method, pattern, auth=True):
    def deco(f):
        ROUTES.append((method, re.compile("^" + pattern + "$"), f, auth))
        return f
    return deco


def need_int(body, key, lo, hi):
    v = body.get(key)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise ApiError(400, f"{key} must be an integer between {lo} and {hi}")
    return v


@route("GET", "/api/config", auth=False)
def config(db, user, body, headers):
    return {"profile": PROFILE_KEY, **{k: v for k, v in PROFILE.items() if k != "seed"},
            "hold_ttl": HOLD_TTL, "max_seats": MAX_SEATS}


@route("GET", "/api/health", auth=False)
def health(db, user, body, headers):
    return {"ok": True}


@route("POST", "/api/signup", auth=False)
def signup(db, user, body, headers):
    email = str(body.get("email", "")).strip().lower()
    name = str(body.get("name", "")).strip()
    pw = str(body.get("password", ""))
    role = "organiser" if body.get("role") == "organiser" else "user"
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise ApiError(400, "Enter a valid email")
    if not name or len(name) > 80:
        raise ApiError(400, "Name is required")
    if len(pw) < 6:
        raise ApiError(400, "Password must be at least 6 characters")
    salt = secrets.token_bytes(16)
    try:
        with tx(db):
            cur = db.execute("INSERT INTO users(email,name,pw_hash,salt,role,created_at) VALUES(?,?,?,?,?,?)",
                             (email, name, hash_pw(pw, salt), salt, role, time.time()))
            uid = cur.lastrowid
            tok = new_session(db, uid)
    except sqlite3.IntegrityError:
        raise ApiError(409, "That email is already registered")
    u = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return 201, {"token": tok, "user": user_json(u)}


@route("POST", "/api/login", auth=False)
def login(db, user, body, headers):
    email = str(body.get("email", "")).strip().lower()
    pw = str(body.get("password", ""))
    u = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not u or not hmac.compare_digest(u["pw_hash"], hash_pw(pw, u["salt"])):
        raise ApiError(401, "Wrong email or password")
    with tx(db):
        tok = new_session(db, u["id"])
    return {"token": tok, "user": user_json(u)}


@route("POST", "/api/logout")
def logout(db, user, body, headers):
    with tx(db):
        db.execute("DELETE FROM sessions WHERE token=?", (headers.get("Authorization", "")[7:],))
    return {"ok": True}


@route("GET", "/api/me")
def me(db, user, body, headers):
    return {"user": user_json(user)}


@route("GET", "/api/events")
def list_events(db, user, body, headers):
    t = time.time()
    rows = db.execute(EVENT_SQL + " ORDER BY e.id", {"t": t}).fetchall()
    return {"events": [event_json(r) for r in rows], "server_time": t, "hold_ttl": HOLD_TTL}


@route("GET", r"/api/events/(\d+)")
def get_event(db, user, body, headers, eid):
    t = time.time()
    r = db.execute(EVENT_SQL + " WHERE e.id=:id", {"t": t, "id": int(eid)}).fetchone()
    if not r:
        raise ApiError(404, "Event not found")
    return {"event": event_json(r), "server_time": t}


@route("POST", "/api/events")
def create_event(db, user, body, headers):
    if user["role"] != "organiser":
        raise ApiError(403, "Only organisers can create events")
    name = str(body.get("name", "")).strip()
    if not name or len(name) > 120:
        raise ApiError(400, "Event name is required")
    cap = need_int(body, "capacity", 1, 1_000_000)
    venue = str(body.get("venue", "")).strip()[:120] or None
    starts = str(body.get("starts_at", "")).strip()[:40] or None
    with tx(db):
        cur = db.execute("INSERT INTO events(name,venue,starts_at,capacity,remaining,created_by,created_at) VALUES(?,?,?,?,?,?,?)",
                         (name, venue, starts, cap, cap, user["id"], time.time()))
        eid = cur.lastrowid
    r = db.execute(EVENT_SQL + " WHERE e.id=:id", {"t": time.time(), "id": eid}).fetchone()
    return 201, {"event": event_json(r)}


@route("GET", r"/api/events/(\d+)/reconcile")
def reconcile(db, user, body, headers, eid):
    """G5: recompute availability from the rows and compare with the DB counter."""
    t = time.time()
    r = db.execute(EVENT_SQL + " WHERE e.id=:id", {"t": t, "id": int(eid)}).fetchone()
    if not r:
        raise ApiError(404, "Event not found")
    unswept = db.execute("SELECT COALESCE(SUM(seats),0) s FROM holds WHERE event_id=? AND status='active'", (r["id"],)).fetchone()["s"]
    expected_counter = r["capacity"] - unswept - r["confirmed"]
    available = r["capacity"] - r["active_holds"] - r["confirmed"]
    return {"event_id": r["id"], "capacity": r["capacity"], "active_holds": r["active_holds"],
            "confirmed_bookings": r["confirmed"], "available": available, "db_counter": r["remaining"],
            "expected_counter": expected_counter,
            "ok": r["remaining"] == expected_counter and 0 <= available <= r["capacity"]}


@route("POST", r"/api/events/(\d+)/holds")
def create_hold(db, user, body, headers, eid):
    n = need_int(body, "seats", 1, MAX_SEATS)
    eid = int(eid)
    with tx(db):
        expire_lapsed(db, eid)  # lazy expiry so lapsed seats are bookable immediately
        if not db.execute("SELECT 1 FROM events WHERE id=?", (eid,)).fetchone():
            raise ApiError(404, "Event not found")
        # THE guarantee: one conditional UPDATE; CHECK(remaining>=0) is the backstop.
        cur = db.execute("UPDATE events SET remaining = remaining - ? WHERE id=? AND remaining >= ?", (n, eid, n))
        if cur.rowcount != 1:
            raise ApiError(409, "Not enough seats available")
        t = time.time()
        cur = db.execute("INSERT INTO holds(event_id,user_id,seats,status,expires_at,created_at) VALUES(?,?,?,'active',?,?)",
                         (eid, user["id"], n, t + HOLD_TTL, t))
        hid = cur.lastrowid
    h = db.execute("SELECT * FROM holds WHERE id=?", (hid,)).fetchone()
    return 201, {"hold": hold_json(h, time.time()), "ttl_seconds": HOLD_TTL, "server_time": time.time()}


@route("POST", r"/api/holds/(\d+)/confirm")
def confirm_hold(db, user, body, headers, hid):
    key = (headers.get("Idempotency-Key") or str(body.get("idempotency_key", ""))).strip()
    if not key or len(key) > 128:
        raise ApiError(400, "Idempotency-Key header is required")
    hid = int(hid)
    with tx(db):
        prior = db.execute("SELECT * FROM bookings WHERE user_id=? AND idem_key=?", (user["id"], key)).fetchone()
        if prior:  # G3: replay returns the stored result
            if prior["hold_id"] != hid:
                raise ApiError(409, "Idempotency key already used for a different hold")
            return 200, {"booking": booking_json(prior), "replayed": True}
        h = db.execute("SELECT * FROM holds WHERE id=?", (hid,)).fetchone()
        if not h:
            raise ApiError(404, "Hold not found")
        if h["user_id"] != user["id"]:  # G4
            raise ApiError(403, "This hold belongs to another user")
        if h["status"] == "active" and h["expires_at"] <= time.time():
            expire_lapsed(db, h["event_id"])
            h = db.execute("SELECT * FROM holds WHERE id=?", (hid,)).fetchone()
        if h["status"] == "expired":
            raise ApiError(410, "Hold expired - seats were released")
        if h["status"] != "active":
            raise ApiError(409, f"Hold is already {h['status']}")
        db.execute("UPDATE holds SET status='confirmed' WHERE id=?", (hid,))  # seats stay counted
        cur = db.execute("INSERT INTO bookings(hold_id,event_id,user_id,seats,status,idem_key,created_at) VALUES(?,?,?,?,'confirmed',?,?)",
                         (hid, h["event_id"], user["id"], h["seats"], key, time.time()))
        bid = cur.lastrowid
    b = db.execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
    return 201, {"booking": booking_json(b), "replayed": False}


@route("POST", r"/api/holds/(\d+)/cancel")
def cancel_hold(db, user, body, headers, hid):
    hid = int(hid)
    with tx(db):
        h = db.execute("SELECT * FROM holds WHERE id=?", (hid,)).fetchone()
        if not h:
            raise ApiError(404, "Hold not found")
        if h["user_id"] != user["id"]:
            raise ApiError(403, "This hold belongs to another user")
        cur = db.execute("UPDATE holds SET status='cancelled' WHERE id=? AND status='active'", (hid,))
        if cur.rowcount:
            db.execute("UPDATE events SET remaining = remaining + ? WHERE id=?", (h["seats"], h["event_id"]))
        elif h["status"] not in ("cancelled", "expired"):
            raise ApiError(409, "Hold is already confirmed - cancel the booking instead")
    h = db.execute("SELECT * FROM holds WHERE id=?", (hid,)).fetchone()
    return {"hold": hold_json(h, time.time())}


@route("POST", r"/api/bookings/(\d+)/cancel")
def cancel_booking(db, user, body, headers, bid):
    bid = int(bid)
    with tx(db):
        b = db.execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
        if not b:
            raise ApiError(404, "Booking not found")
        if b["user_id"] != user["id"]:
            raise ApiError(403, "This booking belongs to another user")
        cur = db.execute("UPDATE bookings SET status='cancelled' WHERE id=? AND status='confirmed'", (bid,))
        if cur.rowcount:
            db.execute("UPDATE events SET remaining = remaining + ? WHERE id=?", (b["seats"], b["event_id"]))
    b = db.execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
    return {"booking": booking_json(b)}


@route("GET", "/api/my")
def my(db, user, body, headers):
    t = time.time()
    holds = db.execute("SELECT h.*, e.name AS event_name FROM holds h JOIN events e ON e.id=h.event_id "
                       "WHERE h.user_id=? ORDER BY h.id DESC LIMIT 200", (user["id"],)).fetchall()
    books = db.execute("SELECT b.*, e.name AS event_name FROM bookings b JOIN events e ON e.id=b.event_id "
                       "WHERE b.user_id=? ORDER BY b.id DESC LIMIT 200", (user["id"],)).fetchall()
    return {"holds": [hold_json(h, t) for h in holds], "bookings": [booking_json(b) for b in books], "server_time": t}


# ---------------------------------------------------------------- http
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/index.html": ("index.html", "text/html; charset=utf-8"),
          "/hero.svg": ("hero.svg", "image/svg+xml"), "/hero.jpg": ("hero.jpg", "image/jpeg"),
          "/hero-bus.svg": ("hero-bus.svg", "image/svg+xml"), "/hero-movie.svg": ("hero-movie.svg", "image/svg+xml")}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # BaseHTTPRequestHandler calls this for protocol-level messages. Never log
        # request headers (which may contain bearer tokens).
        logger.info("http client=%s message=%s", self.client_address[0], fmt % args)

    def log_request(self, code="-", size="-"):
        logger.info("request client=%s method=%s path=%s status=%s bytes=%s",
                    self.client_address[0], self.command, self.path.split("?", 1)[0], code, size)

    def _send(self, status, payload, ctype="application/json"):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store" if ctype == "application/json" else "public, max-age=300")
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, method):
        path = self.path.split("?")[0].rstrip("/") or "/"
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if method == "GET" and path in STATIC:
            fn, ctype = STATIC[path]
            fp = os.path.join(ROOT, fn)
            if not os.path.exists(fp):
                return self._send(404, {"error": "Not found"})
            with open(fp, "rb") as f:
                return self._send(200, f.read(), ctype)
        for m, rx, fn, needs_auth in ROUTES:
            mt = rx.match(path)
            if m != method or not mt:
                continue
            db = connect()
            try:
                body = {}
                if raw:
                    try:
                        body = json.loads(raw)
                        if not isinstance(body, dict):
                            raise ValueError
                    except ValueError:
                        raise ApiError(400, "Body must be a JSON object")
                user = auth_user(db, self.headers)
                if needs_auth and not user:
                    raise ApiError(401, "Please log in")
                res = fn(db, user, body, self.headers, *mt.groups())
                status, payload = res if isinstance(res, tuple) else (200, res)
                return self._send(status, payload)
            except ApiError as e:
                if e.status >= 500:
                    logger.error("api_error status=%s method=%s path=%s error=%s", e.status, method, path, e.msg)
                elif e.status >= 400:
                    logger.warning("api_rejected status=%s method=%s path=%s error=%s", e.status, method, path, e.msg)
                return self._send(e.status, {"error": e.msg})
            except sqlite3.OperationalError:
                logger.exception("database_operational_error method=%s path=%s", method, path)
                return self._send(503, {"error": "Service temporarily busy; please retry"})
            except Exception:
                logger.exception("unhandled_request_error method=%s path=%s", method, path)
                return self._send(500, {"error": "Internal server error"})
            finally:
                db.close()
        self._send(404, {"error": "Not found"})

    def do_GET(self):
        self._handle("GET")

    def do_HEAD(self):
        # Render and browsers probe with HEAD; answer it like GET without a body instead of 501.
        path = self.path.split("?")[0].rstrip("/") or "/"
        fn_ctype = STATIC.get(path)
        fp = os.path.join(ROOT, fn_ctype[0]) if fn_ctype else None
        if fn_ctype and os.path.exists(fp):
            self.send_response(200)
            self.send_header("Content-Type", fn_ctype[1])
            self.send_header("Content-Length", str(os.path.getsize(fp)))
        elif path.startswith("/api/health"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "0")
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        self._handle("POST")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 512


def sweeper():
    """G2: background sweeper. Lazy expiry in create_hold covers the gap between sweeps."""
    while True:
        time.sleep(SWEEP_EVERY)
        db = None
        try:
            db = connect()
            with tx(db):
                expired = expire_lapsed(db)
                deleted = db.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),)).rowcount
            if expired or deleted:
                logger.info("background_sweep expired_holds=%s deleted_sessions=%s", expired, deleted)
        except Exception:
            logger.exception("background_sweeper_failed")
        finally:
            if db is not None:
                db.close()


def seed():
    db = connect()
    if db.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]:
        db.close()
        return
    salt = secrets.token_bytes(16)
    pw = os.environ.get("ORGANISER_PASSWORD", "organiser123")
    with tx(db):
        cur = db.execute("INSERT OR IGNORE INTO users(email,name,pw_hash,salt,role,created_at) VALUES(?,?,?,?,'organiser',?)",
                         ("organiser@demo.local", "Park Organiser", hash_pw(pw, salt), salt, time.time()))
        uid = db.execute("SELECT id FROM users WHERE email='organiser@demo.local'").fetchone()["id"]
        for name, venue, when, cap in PROFILE["seed"]:
            db.execute("INSERT INTO events(name,venue,starts_at,capacity,remaining,created_by,created_at) VALUES(?,?,?,?,?,?,?)",
                       (name, venue, when, cap, cap, uid, time.time()))
    db.close()


def main():
    init_db()
    seed()
    threading.Thread(target=sweeper, daemon=True).start()
    port = int(os.environ.get("PORT", "8000"))
    logger.info("server_start port=%s hold_ttl=%s db=%s", port, HOLD_TTL, DB_PATH)
    try:
        Server(("0.0.0.0", port), Handler).serve_forever()
    except KeyboardInterrupt:
        logger.info("server_shutdown reason=keyboard_interrupt")


if __name__ == "__main__":
    main()
