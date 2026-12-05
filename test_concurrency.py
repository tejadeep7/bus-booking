#!/usr/bin/env python3
"""Black-box tests for G1-G5. Starts its own server on a temp DB with a 2s hold TTL."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

PORT = 8791
BASE = f"http://127.0.0.1:{PORT}/api"
results = []


def call(method, path, body=None, token=None, key=None):
    req = urllib.request.Request(BASE + path, method=method, data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if key:
        req.add_header("Idempotency-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def check(name, cond, extra=""):
    results.append(cond)
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if extra else ""))


def signup(i, role="user"):
    s, d = call("POST", "/signup", {"email": f"u{i}_{time.time_ns()}@t.io", "name": f"U{i}", "password": "secret1", "role": role})
    assert s == 201, d
    return d["token"]


def race(n, fn):
    barrier = threading.Barrier(n)
    out = [None] * n

    def run(i):
        barrier.wait()
        out[i] = fn(i)
    ts = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    return out


def mk_event(org, cap):
    s, d = call("POST", "/events", {"name": f"E{cap}", "capacity": cap}, org)
    assert s == 201, d
    return d["event"]["id"]


def recon(eid, tok):
    return call("GET", f"/events/{eid}/reconcile", token=tok)[1]


def main():
    tmp = tempfile.mkdtemp()
    env = dict(os.environ, PORT=str(PORT), DB_PATH=os.path.join(tmp, "t.db"), HOLD_TTL="2")
    srv = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")], env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try:
                if call("GET", "/health")[0] == 200:
                    break
            except Exception:
                time.sleep(0.2)
        org = signup(0, "organiser")
        users = [signup(i) for i in range(1, 61)]

        # G1: 60 users race for 20 single seats
        eid = mk_event(org, 20)
        out = race(60, lambda i: call("POST", f"/events/{eid}/holds", {"seats": 1}, users[i])[0])
        check("G1 60 racers, cap 20 -> exactly 20 holds", out.count(201) == 20 and out.count(409) == 40, f"201={out.count(201)} 409={out.count(409)}")
        r = recon(eid, org)
        check("G1/G5 available=0 and books reconcile", r["available"] == 0 and r["ok"], str(r))

        # last seat
        e1 = mk_event(org, 1)
        out = race(40, lambda i: call("POST", f"/events/{e1}/holds", {"seats": 1}, users[i])[0])
        check("G1 last seat: exactly one winner of 40", out.count(201) == 1, f"201={out.count(201)}")

        # multi-seat
        e2 = mk_event(org, 10)
        out = race(30, lambda i: call("POST", f"/events/{e2}/holds", {"seats": 3}, users[i])[0])
        r = recon(e2, org)
        check("G1 multi-seat: 3 holds of 3 win, 1 seat left", out.count(201) == 3 and r["available"] == 1 and r["ok"], str(r))

        # G2: TTL release
        time.sleep(3.5)
        r = recon(eid, org)
        check("G2 holds lapse -> seats bookable again", r["available"] == 20 and r["ok"], str(r))
        sa, da = call("POST", f"/events/{eid}/holds", {"seats": 10}, users[0])
        sb, db_ = call("POST", f"/events/{eid}/holds", {"seats": 10}, users[1])
        check("G2 all 20 re-held after expiry (2 x 10)", sa == 201 and sb == 201, str((sa, sb)))
        call("POST", f"/holds/{da['hold']['id']}/cancel", {}, users[0])
        call("POST", f"/holds/{db_['hold']['id']}/cancel", {}, users[1])

        # G3: idempotent confirm
        e3 = mk_event(org, 10)
        s, h = call("POST", f"/events/{e3}/holds", {"seats": 2}, users[1])
        hid = h["hold"]["id"]
        out = race(15, lambda i: call("POST", f"/holds/{hid}/confirm", {}, users[1], key="K-1"))
        codes = [o[0] for o in out]
        ids = {o[1]["booking"]["id"] for o in out}
        my = call("GET", "/my", token=users[1])[1]
        check("G3 15 concurrent confirms, same key -> 1 booking", codes.count(201) == 1 and codes.count(200) == 14 and len(ids) == 1
              and len([b for b in my["bookings"] if b["event_id"] == e3]) == 1, f"codes={sorted(set(codes))} ids={ids}")
        s, d = call("POST", f"/holds/{hid}/confirm", {}, users[1], key="K-2")
        check("G3 different key on confirmed hold refused", s == 409, str(d))
        r = recon(e3, org)
        check("G5 after confirm: 8 available, reconciled", r["available"] == 8 and r["confirmed_bookings"] == 2 and r["ok"], str(r))

        # G4: ownership
        bid = list(ids)[0]
        s1 = call("POST", f"/holds/{hid}/confirm", {}, users[2], key="K-X")[0]
        s2, h2 = call("POST", f"/events/{e3}/holds", {"seats": 1}, users[1])
        s3 = call("POST", f"/holds/{h2['hold']['id']}/cancel", {}, users[2])[0]
        s4 = call("POST", f"/bookings/{bid}/cancel", {}, users[2])[0]
        s5 = call("POST", f"/holds/{h2['hold']['id']}/confirm", {}, users[2], key="K-Y")[0]
        check("G4 other user refused 403 on confirm/cancel hold/cancel booking", (s1, s3, s4, s5) == (403, 403, 403, 403), str((s1, s3, s4, s5)))
        check("G4 unauthenticated refused 401", call("GET", "/events")[0] == 401)

        # cancel returns seats
        call("POST", f"/holds/{h2['hold']['id']}/cancel", {}, users[1])
        call("POST", f"/bookings/{bid}/cancel", {}, users[1])
        r = recon(e3, org)
        check("Cancel hold + booking returns seats", r["available"] == 10 and r["ok"], str(r))

        # expired hold cannot be confirmed
        s, h3 = call("POST", f"/events/{e3}/holds", {"seats": 1}, users[3])
        time.sleep(3)
        s, d = call("POST", f"/holds/{h3['hold']['id']}/confirm", {}, users[3], key="K-Z")
        check("Expired hold confirm -> 410", s == 410, str(d))

        # chaos: mixed hold/confirm/cancel storm, then reconcile
        e4 = mk_event(org, 25)

        def storm(i):
            t = users[i % 60]
            s, d = call("POST", f"/events/{e4}/holds", {"seats": 1 + i % 3}, t)
            if s == 201 and i % 3 == 0:
                call("POST", f"/holds/{d['hold']['id']}/confirm", {}, t, key=f"s{i}")
            elif s == 201 and i % 3 == 1:
                call("POST", f"/holds/{d['hold']['id']}/cancel", {}, t)
        race(60, storm)
        r = recon(e4, org)
        check("G1/G5 mixed storm stays within capacity and reconciles", 0 <= r["available"] <= 25 and r["ok"], str(r))
    finally:
        srv.terminate()
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
