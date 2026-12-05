# ParkPass Hyderabad - limited-capacity seat booking

A booking backend that hands out exactly the seats that exist, under concurrent load.
Python standard library + SQLite (WAL). No third-party packages.

- **Live app:** `<PASTE YOUR RENDER URL HERE>`
- **Repository:** `<PASTE YOUR GITHUB URL HERE>`
- **Demo organiser login:** `organiser@demo.local` / the value of `ORGANISER_PASSWORD` (default `organiser123` locally)

This is an independent demo. It is not affiliated with any amusement park operator.

## Three apps, one engine
Set the environment variable `APP_PROFILE` to pick which app this deployment runs. Only labels, colours and seed data
differ; the inventory, hold, confirm and cancel logic is identical, so the same guarantees (G1-G5) hold for all three.

| `APP_PROFILE` | App | Unit |
|---|---|---|
| `wonderla` (default) | ParkPass Hyderabad: day-pass tickets | ticket |
| `bus` | RoadRunner Bus Booking: intercity trips | seat |
| `movie` | CineHold Movie Tickets: shows | seat |

Run each one as its own Render service (own `APP_PROFILE`, own database file or disk). `GET /api/config` returns the
active profile; `HEAD` requests are answered, which Render uses when waking a sleeping free instance.

## What it does
| Requirement | Where |
|---|---|
| Sign up / log in | `POST /api/signup`, `/api/login` (PBKDF2 password hashes, bearer session tokens) |
| Create event (name + fixed capacity) | `POST /api/events` (organiser role only) |
| Browse with live availability | `GET /api/events` (UI polls every 4s) |
| Hold 1..N seats with visible TTL | `POST /api/events/{id}/holds`, 120s default, countdown shown in UI |
| Idempotent confirm | `POST /api/holds/{id}/confirm` with `Idempotency-Key` header |
| Cancel hold / booking, or let TTL lapse | `POST /api/holds/{id}/cancel`, `POST /api/bookings/{id}/cancel`, sweeper |
| My holds and bookings | `GET /api/my` (My bookings page) |
| Books reconcile | `GET /api/events/{id}/reconcile` |

## How the guarantees are enforced
**G1 No oversell.** Every claim is a single conditional statement run inside `BEGIN IMMEDIATE`:

    UPDATE events SET remaining = remaining - :n WHERE id = :id AND remaining >= :n

The code checks `rowcount == 1`; zero rows means 409. The table also carries
`CHECK (remaining >= 0 AND remaining <= capacity)`, so even a coding mistake cannot push the counter out of range.
There is no read-then-check in application code.

**G2 Holds release themselves.** A background sweeper runs every 2 seconds, and every new hold first expires lapsed
holds for that event (lazy expiry). A lapsed hold also cannot be confirmed (HTTP 410), even before the sweeper runs.

**G3 Idempotent confirm.** Bookings have `UNIQUE(user_id, idem_key)` and `UNIQUE(hold_id)`. The lookup and insert run
inside one write transaction, so 15 simultaneous confirms with one key produce one booking (first call 201, replays 200
with `replayed: true`). Reusing a key for a different hold returns 409.

**G4 Owners only.** Every confirm and cancel loads the row and compares `user_id` to the session user on the server.
Another user's id returns 403. Unauthenticated calls return 401.

**G5 Books reconcile.** `available = capacity - active_holds - confirmed_bookings`, computed from the rows. The
reconcile endpoint compares it with the stored counter and reports `ok: true/false`.

Input checks: seats must be an integer from 1 to 10 (zero, negative, fractional and boolean values are rejected),
capacity must be an integer from 1 to 1,000,000.

## Run locally
    python3 server.py                 # http://localhost:8000
    python3 test_concurrency.py       # starts its own server on a temp DB, runs 14 checks

Needs Python 3.9+.

## Configuration (environment variables)
| Variable | Default | Meaning |
|---|---|---|
| `PORT` | 8000 | listen port |
| `DB_PATH` | `./booking.db` | SQLite file (use a persistent disk in production) |
| `APP_PROFILE` | `wonderla` | `wonderla`, `bus` or `movie` |
| `HOLD_TTL` | 120 | hold lifetime in seconds |
| `MAX_SEATS_PER_HOLD` | 10 | upper bound for one hold |
| `ORGANISER_PASSWORD` | `organiser123` | password of the seeded demo organiser; **set this on the host** |

Schema is created automatically on startup (`CREATE TABLE IF NOT EXISTS`) and three demo events are seeded once.

## Tests
`test_concurrency.py` drives the real HTTP server with simultaneous requests and checks:
60 users racing for 20 seats; 40 racing for the last seat; multi-seat races; TTL expiry and re-booking;
15 concurrent confirms with one key; ownership refusals on confirm, cancel hold and cancel booking; cancel returns seats;
expired hold cannot be confirmed; a mixed hold/confirm/cancel storm that must reconcile. Last run: 14 of 14 passed.

## Deploy (Render, Docker)
1. Push this repo to GitHub.
2. Render: New, Web Service, pick the repo, Language **Docker**, Root Directory empty, Dockerfile Path `./Dockerfile`.
3. Environment variable: `ORGANISER_PASSWORD` = a password you choose.
4. Disk: add a disk mounted at `/data` (the Dockerfile sets `DB_PATH=/data/booking.db`). Disks need a paid instance;
   on the free tier the database resets on restart.
5. Keep a single instance (SQLite is a single-writer database).
6. Check `https://<your-service>.onrender.com/api/health` returns `{"ok": true}`.

## Design decisions and known limits
- **Why SQLite:** the write lock makes the conditional UPDATE trivially race-free. The trade-off is one instance.
  Moving to Postgres would keep the same statement (or use `SELECT ... FOR UPDATE`) and allow several instances.
- **Counter plus rows:** `events.remaining` is the fast guard; holds and bookings are the source of truth that the
  reconcile endpoint checks it against.
- Anyone can tick "organiser" at sign-up so the demo can be exercised without an admin step. A real deployment would
  restrict this.
- No rate limiting, no email verification, no password reset.
- Session tokens are stored as plain random strings in the database.
- Time-based expiry uses the server clock only.

## Files
    server.py            API, auth, inventory logic, sweeper, static serving
    index.html           single-page UI
    hero.svg / hero.jpg  header image (hero.jpg optional, falls back to hero.svg)
    hero-bus.svg, hero-movie.svg   header images for the bus and movie profiles
    test_concurrency.py  concurrency and correctness tests
    Dockerfile           deploy image
    PROMPTS.md           where the AI was wrong and what I did about it
