"""One writer of the write case W1 (docs/performance/write-case-pilot-plan.md).

A closed loop over one keep-alive connection. It writes its own targets in
order, whole rounds, and ends by count: the next request starts when the
last one is answered. One process is one phase (a warm-up or the measured
rounds); the runner starts every writer of a phase with the same start time.
A changing-value phase gives a value for each round; a fixed-value phase
gives the same value for all.

Each request carries its own createTime: the phase's base plus one
millisecond for each request of this writer, so it is strictly later than
the one before for the same target. Alerta takes a history entry's
update_time from it (alert.py), reads the current value by it, and stores
milliseconds.

The answer to POST /alert holds the whole history, so its size grows with
the history's depth. The client reads all of it (the server's work and the
transfer are part of the cost) but keeps only the last TAIL bytes; the ids
are parsed after the phase. The top-level keys are sorted, so the two ids
(the alert's, which stays, and lastReceiveId, the request's) come after
`history`, in the tail.

It then writes a gzip JSON file: the phase's facts and every request as
[target index, round, HTTP status (0 = no answer), start, end, alert id,
lastReceiveId, createTime as milliseconds since 1970], times in microseconds
after the start time; an id that was not found is null, and a lost
connection stops the writer at once: its outcome is not known, so the
phase is not scored. The connection is never opened a second time: a whole
answer that ends the connection while requests are still planned stops the
writer too, and `closed_after` is the index of that request. Times are taken
from the monotonic clock, tied to the wall clock once, directly after the
wait for the start; `anchor_us` is that moment and `ready_us` the moment the
writer began to wait, both after the start time (ready_us must be negative).
The facts in the file are what the writer was given (`phase_sha256` is the
phase file's); the runner compares them with its own plan.

Standard library only; run with `python3 -I`.
Arguments: host port writer-number phase-file start-at(time.time) out-file.
  or: --self-test
The API key comes from BENCH_KEY in the environment. The phase file is JSON:
  {"targets": [{"resource", "event", "environment", "severity", "service",
                "text", "timeout", "values": [one per round]}],
   "rounds": R, "base_ms": milliseconds since 1970}
"""

import gzip
import hashlib
import http.client
import json
import os
import re
import socket
import sys
import time
from datetime import datetime, timezone

TAIL = 8192
UUID = rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
RECEIVE_ID = re.compile(rb'"lastReceiveId"\s*:\s*"(' + UUID + rb')"')
ANSWER_ID = re.compile(rb'"id"\s*:\s*"(' + UUID + rb')"\s*,\s*"status"\s*:\s*"ok"\s*\}\s*\Z')


def api_time(ms):
    """Milliseconds since 1970 as the form that Alerta's DateTime.parse reads."""
    seconds, rest = divmod(ms, 1000)
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{rest:03d}Z"


def body(target, value, create_ms):
    """One duplicate of a target: the same identity, timeout, service and
    text as the target, and the round's value and createTime."""
    return json.dumps({"resource": target["resource"], "event": target["event"],
                       "environment": target["environment"], "severity": target["severity"],
                       "service": target["service"], "text": target["text"],
                       "timeout": target["timeout"], "value": value,
                       "createTime": api_time(create_ms)}).encode()


def order(targets, rounds, base_ms):
    """(target index, round, value, createTime in ms) of every request in
    sending order. createTime rises by one ms for every request of this
    writer, so it rises for each of its targets too."""
    k = 0
    for rnd in range(rounds):
        for i, target in enumerate(targets):
            yield i, rnd, target["values"][rnd], base_ms + k
            k += 1


def parse_tail(tail):
    """(alert id, lastReceiveId) of an answer from its last bytes, or None
    for a part that is absent. The last lastReceiveId of the body is the
    alert's: the keys after `history` are sorted and come after it."""
    ids = RECEIVE_ID.findall(tail)
    m = ANSWER_ID.search(tail)
    return (m.group(1).decode() if m else None, ids[-1].decode() if ids else None)


def check_phase(phase):
    """Refuse a phase whose plan is not what the cell says."""
    if phase["rounds"] < 1 or not phase["targets"]:
        raise SystemExit("a phase needs at least one round and one target")
    for t in phase["targets"]:
        if len(t["values"]) != phase["rounds"]:
            raise SystemExit(f"{t['resource']}: {len(t['values'])} values for {phase['rounds']} rounds")
        if not all(isinstance(v, str) for v in t["values"]):
            raise SystemExit(f"{t['resource']}: a value that is not a string")


def connect(host, port):
    conn = http.client.HTTPConnection(host, port, timeout=60)
    conn.auto_open = 0  # http.client would open a second connection by itself
    conn.connect()
    conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return conn


def run(host, port, number, phase, start_at, phase_sha256):
    headers = {"Authorization": f"Key {os.environ['BENCH_KEY']}", "Accept": "application/json",
               "Accept-Encoding": "identity", "Content-Type": "application/json"}
    targets, rounds = phase["targets"], phase["rounds"]
    plan = list(order(targets, rounds, phase["base_ms"]))
    bodies = [body(targets[i], value, ms) for i, _, value, ms in plan]
    conn = connect(host, port)
    raw_out, closed_after = [], None
    ready = time.time()
    time.sleep(max(0.0, start_at - ready))
    anchor, mono = time.time(), time.perf_counter_ns()
    for k, ((i, rnd, _, ms), payload) in enumerate(zip(plan, bodies)):
        t0 = time.perf_counter_ns()
        status, tail, last = 0, b"", False
        try:
            conn.request("POST", "/alert", body=payload, headers=headers)
            response = conn.getresponse()
            chunk = response.read()
            status, tail, last = response.status, chunk[-TAIL:], response.will_close
        except (http.client.HTTPException, OSError):
            raw_out.append((i, rnd, 0, t0, time.perf_counter_ns(), b"", ms))
            break
        raw_out.append((i, rnd, status, t0, time.perf_counter_ns(), tail, ms))
        if last and k + 1 < len(plan):
            closed_after = k
            break
    conn.close()
    anchor_us = round((anchor - start_at) * 1e6)
    requests = []
    for i, rnd, status, t0, t1, tail, ms in raw_out:
        ident, receive = parse_tail(tail) if status == 201 else (None, None)
        requests.append([i, rnd, status, anchor_us + (t0 - mono) // 1000, anchor_us + (t1 - mono) // 1000,
                         ident, receive, ms])
    return {"number": number, "start_at": start_at, "rounds": rounds, "targets": len(targets),
            "base_ms": phase["base_ms"], "planned": len(plan), "phase_sha256": phase_sha256,
            "ready_us": round((ready - start_at) * 1e6), "anchor_us": anchor_us,
            "closed_after": closed_after, "requests": requests}


def self_test():
    base = 1_764_000_000_123
    assert api_time(base) == "2025-11-24T16:00:00.123Z", api_time(base)
    assert api_time(1_764_000_000_000) == "2025-11-24T16:00:00.000Z"
    targets = [{"resource": f"r{i}", "event": "E", "environment": "Production", "severity": "major",
                "service": ["web"], "text": "t", "timeout": 86400, "values": ["a", "b"]} for i in range(3)]
    plan = list(order(targets, 2, base))
    assert [(i, r) for i, r, _, _ in plan] == [(0, 0), (1, 0), (2, 0), (0, 1), (1, 1), (2, 1)]
    assert [ms - base for *_, ms in plan] == list(range(6))
    for i in range(3):  # strictly later for each target
        mine = [ms for j, _, _, ms in plan if j == i]
        assert all(a < b for a, b in zip(mine, mine[1:]))
    sent = json.loads(body(targets[0], "a", base))
    assert sent["value"] == "a" and sent["createTime"] == "2025-11-24T16:00:00.123Z"
    assert "customer" not in sent and "tags" not in sent and "status" not in sent
    # The tail of an answer: a long history before the ids, the text after them.
    answer = {"alert": {"history": [{"id": "x" * 30, "text": "lastReceiveId"} for _ in range(2000)],
                        "id": "11111111-2222-4333-8444-555555555555",
                        "lastReceiveId": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
                        "text": "plain"}, "id": "11111111-2222-4333-8444-555555555555", "status": "ok"}
    raw = json.dumps(answer, sort_keys=True).encode()
    ident, receive = parse_tail(raw[-TAIL:])
    assert ident == "11111111-2222-4333-8444-555555555555"
    assert receive == "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    assert parse_tail(b"") == (None, None)
    assert parse_tail(b'{"status": "error", "message": "x"}') == (None, None)
    for bad in ({"rounds": 2, "targets": [dict(targets[0], values=["a"])]},
                {"rounds": 0, "targets": targets}, {"rounds": 1, "targets": []},
                {"rounds": 1, "targets": [dict(targets[0], values=[1])]}):
        try:
            check_phase(bad)
        except SystemExit:
            continue
        raise AssertionError(f"accepted: {bad}")


def self_test_run():
    """run() against a stub server on 127.0.0.1 (no Alerta): the planned
    order on one connection, the ids from a long answer, a non-201 answer
    kept as it is, a dropped connection, a truncated answer and a graceful
    close that each stop the writer without a second connection, and a wall
    clock that is set back during the phase."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Stub(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        seen, status, drop, cut, close, connections = [], 201, None, None, None, set()

        def do_POST(self):
            sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            Stub.seen.append((sent, self.headers["Authorization"]))
            Stub.connections.add(self.client_address)
            n = len(Stub.seen) - 1
            if Stub.drop is not None and n == Stub.drop:
                self.close_connection = True
                return
            uid = f"{n:08d}-0000-4000-8000-000000000000"
            alert = {"history": [{"id": "x", "n": i} for i in range(3000)],
                     "id": "11111111-2222-4333-8444-555555555555",
                     "lastReceiveId": uid, "text": "t"}
            raw = json.dumps({"alert": alert, "id": alert["id"], "status": "ok"}, sort_keys=True).encode()
            self.send_response(Stub.status)
            self.send_header("Content-Length", str(len(raw)))
            if n == Stub.close:
                self.send_header("Connection", "close")
            self.end_headers()
            if n == Stub.cut:
                self.close_connection = True
                raw = raw[:len(raw) // 2]
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    old_key = os.environ.get("BENCH_KEY")
    os.environ["BENCH_KEY"] = "stub"
    targets = [{"resource": f"r{i}", "event": "E", "environment": "Production", "severity": "major",
                "service": ["web"], "text": "t", "timeout": 60, "values": ["a", "b"]} for i in range(3)]
    phase = {"targets": targets, "rounds": 2, "base_ms": 1_764_000_000_000}
    try:
        def go():
            Stub.seen.clear()
            Stub.connections.clear()
            return run("127.0.0.1", server.server_address[1], 4, phase, time.time() + 0.2, "sha")
        done = go()
        assert done["planned"] == 6 and [(r[0], r[1]) for r in done["requests"]] == [
            (0, 0), (1, 0), (2, 0), (0, 1), (1, 1), (2, 1)]
        assert [r[2] for r in done["requests"]] == [201] * 6 and len(Stub.connections) == 1
        assert [r[6] for r in done["requests"]] == [f"{n:08d}-0000-4000-8000-000000000000" for n in range(6)]
        assert all(r[5] == "11111111-2222-4333-8444-555555555555" and r[4] >= r[3] for r in done["requests"])
        assert [s["resource"] for s, _ in Stub.seen] == ["r0", "r1", "r2", "r0", "r1", "r2"]
        assert [s["value"] for s, _ in Stub.seen] == ["a", "a", "a", "b", "b", "b"]
        assert {auth for _, auth in Stub.seen} == {"Key stub"}
        assert done["ready_us"] < 0 <= done["anchor_us"] <= done["requests"][0][3], done
        assert (done["phase_sha256"], done["closed_after"], done["targets"]) == ("sha", None, 3)
        assert [r[7] for r in done["requests"]] == [phase["base_ms"] + k for k in range(6)]
        assert [s["createTime"] for s, _ in Stub.seen] == [api_time(phase["base_ms"] + k) for k in range(6)]
        Stub.status = 500
        bad = go()
        assert [r[2] for r in bad["requests"]] == [500] * 6 and all(r[5] is None for r in bad["requests"])
        Stub.status, Stub.drop = 201, 2
        lost = go()
        assert [r[2] for r in lost["requests"]] == [201, 201, 0] and lost["planned"] == 6, lost
        assert lost["closed_after"] is None and len(Stub.connections) == 1
        Stub.drop, Stub.cut = None, 2
        cut = go()
        assert [r[2] for r in cut["requests"]] == [201, 201, 0] and len(Stub.seen) == 3, cut
        Stub.cut, Stub.close = None, 2
        closed = go()
        assert [r[2] for r in closed["requests"]] == [201, 201, 201] and closed["closed_after"] == 2, closed
        assert closed["planned"] == 6 and len(Stub.seen) == 3 and len(Stub.connections) == 1
        Stub.close = 5  # the final answer may end the connection
        final = go()
        assert [r[2] for r in final["requests"]] == [201] * 6 and final["closed_after"] is None, final
        Stub.close = None
        # The client cannot open a second connection by itself.
        conn = connect("127.0.0.1", server.server_address[1])
        conn.close()
        try:
            conn.request("POST", "/alert", body=b"{}")
            raise AssertionError("a second connection was opened")
        except http.client.NotConnected:
            pass
        # A wall clock that goes back during the phase changes no request time.
        real, first = time.time, []

        def back():
            if threading.current_thread() is threading.main_thread():  # the stub reads it too
                first.append(1)
            return real() - (3600 if len(first) > 2 else 0)
        time.time = back
        try:
            start = real() + 0.2
            stepped = run("127.0.0.1", server.server_address[1], 4, phase, start, "sha")
        finally:
            time.time = real
        assert 0 <= stepped["anchor_us"] <= stepped["requests"][0][3] and len(first) == 2, stepped
        assert all(a[4] <= b[3] for a, b in zip(stepped["requests"], stepped["requests"][1:]))
    finally:
        server.shutdown()
        if old_key is None:
            del os.environ["BENCH_KEY"]
        else:
            os.environ["BENCH_KEY"] = old_key


def main():
    if sys.argv[1:] == ["--self-test"]:
        self_test()
        self_test_run()
        print("write_client self-test: passed")
        return
    if len(sys.argv) != 7:
        raise SystemExit(__doc__)
    host, port, number, phase_file, start_at, out = sys.argv[1:7]
    with open(phase_file, "rb") as f:
        raw = f.read()
    phase = json.loads(raw)
    check_phase(phase)
    result = run(host, int(port), int(number), phase, float(start_at), hashlib.sha256(raw).hexdigest())
    with gzip.open(out, "wt") as f:
        json.dump(result, f)


if __name__ == "__main__":
    main()
