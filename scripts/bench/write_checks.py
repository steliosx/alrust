"""Pure checks of the write case W1 (docs/performance/write-case-pilot-plan.md).

Each takes rows as the database gives them and the requests as write_client.py
sent them; nothing here reads a server. `--self-test` runs a small model of
Alerta's duplicate (alert.py 285-336, base.py 223-234) and shows that each of a
list of changed copies is caught.

Standard library only; run with `python3 -I`.
"""

import copy
import hashlib
import importlib.util
import json
import os
import sys
from datetime import datetime, timezone

HISTORY_FIELDS = ("id", "event", "severity", "status", "value", "text", "type",
                  "update_time", "user", "timeout")
LIMIT = 100          # Alerta's HISTORY_LIMIT
MID_FALLBACK = 50
MID_FIRST, MID_LAST = 2, 99
# What the observers read of one alert (write_ops.rows_sql() and the model both
# take the list from here). row_md5 is the digest of the whole row as PostgreSQL
# prints it, every column: two readings that agree in it are of an equal row.
ROW_FIELDS = ("id", "duplicate_count", "value", "status", "event", "severity", "last_receive_id", "history",
              "row_md5")
TARGET_FIELDS = (*ROW_FIELDS, "resource", "environment", "service", "text", "timeout")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def micros(value):
    """Microseconds since 1970 of a time as row_to_json writes it (a value
    without an offset is UTC), or None."""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    d = dt - EPOCH
    return (d.days * 86400 + d.seconds) * 1_000_000 + d.microseconds


def entry(raw):
    """One history entry as its ten fields, its time in microseconds."""
    return tuple(micros(raw.get(f)) if f == "update_time" else raw.get(f) for f in HISTORY_FIELDS)


def seed_problems(row):
    """Is a row's starting history one that Alerta's own ordering can read?
    The newest first, strictly falling times, the newest entry with the
    row's own status and value. `row` is the state at the start of the
    phase, so a second phase (measured after warm-up) is checked the same."""
    target, history = row, row["history"]
    if not history:
        return [f"{target['id']}: an empty history"]
    times = [micros(h.get("update_time")) for h in history]
    out = []
    if any(t is None for t in times):
        return [f"{target['id']}: a time that cannot be read"]
    if any(a <= b for a, b in zip(times, times[1:])):
        out.append(f"{target['id']}: the starting history is not strictly newest first")
    if len(history) > LIMIT:
        out.append(f"{target['id']}: {len(history)} starting entries, over {LIMIT}")
    if history[0].get("value") != row["value"] or history[0].get("status") != row["status"]:
        out.append(f"{row['id']}: the newest entry is not the row's value and status")
    return out


def expected_history(target, seed_history, sent):
    """The history after the target's accepted writes: the actual seed array,
    then for each write whose value differs from the newest value, one entry
    in front, cut at LIMIT. A write with the same value adds none."""
    entries = [entry(h) for h in seed_history]
    for w in sent:
        if w["value"] == entries[0][HISTORY_FIELDS.index("value")]:
            continue
        new = {"id": w["receive_id"], "event": target["event"], "severity": target["severity"],
               "status": target["status"], "value": w["value"], "text": target["text"], "type": "value",
               "update_time": datetime.fromtimestamp(w["create_ms"] / 1000, timezone.utc).isoformat(),
               "user": target["user"], "timeout": target["timeout"]}
        entries = ([entry(new)] + entries)[:LIMIT]
    return entries


def history_problems(name, got, want, fixed):
    """The final history against the wanted one, each a list of entries."""
    if got == want:
        return []
    k = next((i for i, (a, b) in enumerate(zip(got, want)) if a != b), min(len(got), len(want)))
    field = next((f for f, a, b in zip(HISTORY_FIELDS, *(
        (got[k], want[k]) if k < min(len(got), len(want)) else ((), ()))) if a != b), "length")
    what = "the history changed in a fixed-value case, it differs" if fixed else "history differs"
    return [f"{name}: {what} at entry {k} ({field}); {len(got)} entries, {len(want)} expected"]


def id_problems(name, seed_row, ids, seen):
    """Receive ids: none absent, none twice, none the seed's or a history
    entry's, none seen in an earlier phase of the cell (a fixed-value write
    leaves its id in no history entry, so the history alone cannot tell)."""
    out = []
    old = {seed_row["last_receive_id"]} | {h.get("id") for h in seed_row["history"]}
    if None in ids or len(set(ids)) != len(ids) or old & set(ids):
        out.append(f"{name}: receive ids are not fresh and distinct")
    if set(seen) & set(ids):
        out.append(f"{name}: a receive id of an earlier phase is used again")
    return out


def target_problems(target, seed_row, row, sent, changing, seen):
    """What is wrong with one serial target after `sent`, its accepted writes
    in the order of its one writer. `seed_row` and `row` are the same alert
    before and after. `changing`: every value differs from the one before;
    otherwise every value is the stored one and the history must be the
    seed's, whatever was sent. `seen`: the target's receive ids of earlier
    phases."""
    name, out = target["id"], seed_problems(seed_row)
    if not seed_row["history"]:
        return out
    newest = seed_row["history"][0]
    if changing:
        last = newest["value"]
        for k, w in enumerate(sent):
            if w["value"] == last:
                out.append(f"{name}: write {k} does not change the value (the plan is wrong)")
            last = w["value"]
    elif any(w["value"] != newest["value"] for w in sent):
        out.append(f"{name}: a fixed-value write sends another value than the stored one")
    for k, (a, b) in enumerate(zip(sent, sent[1:])):
        if b["create_ms"] <= a["create_ms"]:
            out.append(f"{name}: write {k + 1} is not created later than write {k}")
    time = micros(newest["update_time"])
    if sent and time is not None and sent[0]["create_ms"] * 1000 <= time:
        out.append(f"{name}: the first write is not created later than the newest seed entry")
    out += id_problems(name, seed_row, [w["receive_id"] for w in sent], seen)
    if row["id"] != target["id"]:
        out.append(f"{name}: the row's id is {row['id']!r}")
    seed = [entry(h) for h in seed_row["history"]]
    want = expected_history(target, seed_row["history"], sent) if changing else seed
    out += history_problems(name, [entry(h) for h in row["history"] or []], want, not changing)
    value = sent[-1]["value"] if changing and sent else newest["value"]
    if row["value"] != value or row["status"] != target["status"]:
        out.append(f"{name}: the row's value or status is not the last one sent")
    if row["duplicate_count"] != seed_row["duplicate_count"] + len(sent):
        out.append(f"{name}: duplicate_count {row['duplicate_count']!r}, "
                   f"{seed_row['duplicate_count'] + len(sent)} expected")
    if sent and row["last_receive_id"] != sent[-1]["receive_id"]:
        out.append(f"{name}: last_receive_id is not the last answer's")
    if not sent and row["last_receive_id"] != seed_row["last_receive_id"]:
        out.append(f"{name}: last_receive_id changed with no write")
    if target["event"] != row["event"] or target["severity"] != row["severity"]:
        out.append(f"{name}: the row's event or severity changed")
    return out


def hot_row_problems(target, seed_row, row, answers, seen):
    """A1: many writers, one row, fixed value. `answers` are all accepted
    writes in any order, each {status, alert_id, receive_id, value}. No
    order is claimed. `seen`: the receive ids of earlier phases."""
    out = seed_problems(seed_row)
    if not seed_row["history"]:
        return out
    ids = [a["receive_id"] for a in answers]
    out += id_problems("A1", seed_row, ids, seen)
    if any(a["alert_id"] != target["id"] for a in answers):
        out.append("an answer is not the target's alert")
    if any(a["receive_id"] == a["alert_id"] for a in answers):
        out.append("an answer's lastReceiveId is the alert's own id")
    if any(a["value"] != seed_row["history"][0]["value"] for a in answers):
        out.append("A1 is a fixed-value case: a value differs from the target's")
    out += history_problems("A1", [entry(h) for h in row["history"] or []],
                            [entry(h) for h in seed_row["history"]], True)
    if row["duplicate_count"] - seed_row["duplicate_count"] != len(answers):
        out.append(f"duplicate_count grew by {row['duplicate_count'] - seed_row['duplicate_count']}, "
                   f"{len(answers)} accepted")
    if answers and row["last_receive_id"] not in set(ids):
        out.append("the row's last_receive_id is not one of the answers")
    if row["id"] != target["id"] or row["status"] != target["status"] or row["value"] != seed_row["value"]:
        out.append("the row's id, status or value is not the target's")
    if row["event"] != target["event"] or row["severity"] != target["severity"]:
        out.append("the row's event or severity changed")
    return out


# The plan of a phase. It is made before the writers start and is the only
# source of what a phase should have done: a result never tells its own size.

CHANGING = {"A1": False, "B": False, "C1": True, "Cm": True, "C100": True, "FT": True}
TARGETS = 2000  # distinct alerts of every cell but A1; a constant, never the length of a query's result
# Per client of A1, by profile, in the warm-up and measured. "full": 2,000
# and 4,000 in all. "tiny" is the correctness check (16 targets), never scored.
A1_ROUNDS = {"full": {False: 250, True: 500}, "tiny": {False: 2, True: 4}}


def phase_rounds(case, clients, measured, profile="full"):
    """Rounds of one phase: the warm-up, or the measured one."""
    if case not in CHANGING or clients not in (1, 8) or (case == "A1" and clients != 8) or (
            case == "FT" and not measured) or profile not in A1_ROUNDS:
        raise ValueError(f"no such phase: {case}, {clients} clients, measured {measured}, profile {profile}")
    if case == "A1":
        return A1_ROUNDS[profile][measured]
    return 2 if measured and clients == 8 and case != "FT" else 1


def phase_plan(case, clients, measured, targets, base_ms, start_at, profile="full"):
    """The assignment of every writer of one phase. `targets` are the cell's
    alerts in order, each {id, value (the stored newest), resource, event,
    environment, severity, service, text, timeout}: one for A1, which every
    writer writes, otherwise a multiple of the clients, split into equal
    runs in order. `phase` is the writer's phase file and `sha256` its
    bytes' digest."""
    rounds = phase_rounds(case, clients, measured, profile)
    if (case == "A1") != (len(targets) == 1) or not targets or (case != "A1" and len(targets) % clients):
        raise ValueError(f"{case}: {len(targets)} targets for {clients} clients")
    first = 0 if case == "FT" or not measured else phase_rounds(case, clients, False, profile)
    size = len(targets) // clients
    plans = []
    for w in range(clients):
        mine = [0] if case == "A1" else list(range(w * size, (w + 1) * size))
        values = [[value(t, first + r) if CHANGING[case] else targets[t]["value"] for r in range(rounds)]
                  for t in mine]
        fields = ("resource", "event", "environment", "severity", "service", "text", "timeout")
        phase = json.dumps({"targets": [dict({f: targets[t][f] for f in fields}, values=v)
                                        for t, v in zip(mine, values)],
                            "rounds": rounds, "base_ms": base_ms}).encode()
        plans.append({"case": case, "clients": clients, "profile": profile, "measured": measured,
                      "number": w, "start_at": start_at, "base_ms": base_ms, "rounds": rounds, "targets": mine,
                      "ids": [targets[t]["id"] for t in mine], "values": values,
                      "planned": rounds * len(mine), "phase": phase, "sha256": hashlib.sha256(phase).hexdigest()})
    return plans


def next_base(plans):
    """The first createTime after every one that a phase's writers sent."""
    return max(p["base_ms"] + p["planned"] for p in plans)


def planned_requests(targets, rounds, base_ms):
    """(target, round, createTime ms) of every request of one writer, in
    sending order: each target once per round, the order of the targets."""
    return [(i, r, base_ms + r * targets + i) for r in range(rounds) for i in range(targets)]


def answers_problems(plan, result):
    """One writer's result against its plan: the same writer, start, base,
    rounds, number of targets, total and phase file, ready before the start,
    one connection, and every planned request answered 201 with its
    target's id, in exactly the planned sequence of (target, round,
    createTime)."""
    out, who = [], f"writer {plan['number']}"
    for field, want in (("number", plan["number"]), ("start_at", plan["start_at"]), ("base_ms", plan["base_ms"]),
                        ("rounds", plan["rounds"]), ("targets", len(plan["targets"])),
                        ("planned", plan["planned"]), ("phase_sha256", plan["sha256"])):
        if result[field] != want:
            out.append(f"{who}: {field} is {result[field]!r}, the plan says {want!r}")
    if result["ready_us"] >= 0:
        out.append(f"{who}: not ready at the start")
    if result["closed_after"] is not None:
        out.append(f"{who}: the server closed the connection after request {result['closed_after']}")
    wanted = planned_requests(len(plan["targets"]), plan["rounds"], plan["base_ms"])
    if len(result["requests"]) != len(wanted):
        out.append(f"{who}: {len(result['requests'])} requests, {len(wanted)} planned")
    if [(r[0], r[1], r[7]) for r in result["requests"]] != wanted:
        out.append(f"{who}: the requests are not the planned sequence of target, round and createTime")
    last = 0
    for i, rnd, status, t0, t1, ident, receive, ms in result["requests"]:
        where = f"{who} target {i} round {rnd}"
        if status != 201:
            out.append(f"{where}: status {status}")
        elif not 0 <= i < len(plan["ids"]) or ident != plan["ids"][i]:
            out.append(f"{where}: answer is not the target's alert")
        elif receive is None:
            out.append(f"{where}: no lastReceiveId in the answer")
        elif receive == ident:
            out.append(f"{where}: lastReceiveId is the alert's own id")
        if t1 < t0:
            out.append(f"{where}: a request ends before it starts")
        if t0 < last:
            out.append(f"{where}: a request starts before the start or before the last one ended")
        last = t1
    return out


def phase_problems(plans, results, count, previous=None):
    """A whole phase: one result for each planned writer, every one of the
    `count` targets with exactly one writer (A1: all writers the one
    target), and for a phase after `previous` (that phase's plans) a base
    later than every createTime sent before."""
    out = []
    numbers = sorted(p["number"] for p in plans)
    if not plans or any(numbers != list(range(p["clients"])) for p in plans):
        out.append(f"the plan's writers are {numbers}")
    if sorted(r["number"] for r in results) != numbers:
        out.append(f"results of writers {sorted(r['number'] for r in results)}, planned {numbers}")
    if any(p["case"] == "A1" for p in plans):
        if count != 1 or any(p["targets"] != [0] for p in plans):
            out.append("A1: a writer does not write the one target alone")
    elif sorted(t for p in plans for t in p["targets"]) != list(range(count)):
        out.append("the writers' targets overlap or leave a target out")
    if previous is not None and any(p["base_ms"] < next_base(previous) for p in plans):
        out.append("the base is not later than every createTime of the phase before")
    by_number = {r["number"]: r for r in results}
    for p in plans:
        if p["number"] in by_number:
            out += answers_problems(p, by_number[p["number"]])
    return out


def accepted(plans, results):
    """Each target's accepted writes {status, alert_id, receive_id, value,
    create_ms}, values and times from the plan and ids from the answers, in
    each writer's order. For results in which phase_problems() found
    nothing; anything else is an error."""
    by_number, sent = {r["number"]: r for r in results}, {}
    for p in plans:
        wanted = planned_requests(len(p["targets"]), p["rounds"], p["base_ms"])
        for (i, rnd, ms), r in zip(wanted, by_number[p["number"]]["requests"], strict=True):
            if (r[0], r[1], r[2], r[7]) != (i, rnd, 201, ms):
                raise ValueError(f"writer {p['number']}: not the planned request: {r}")
            sent.setdefault(p["targets"][i], []).append(
                {"status": r[2], "alert_id": r[5], "receive_id": r[6], "value": p["values"][i][rnd], "create_ms": ms})
    return sent


def rows_problems(case, targets, before, after, sent, seen):
    """Every target's row after one phase. `before`, `after`: the rows in the
    targets' order. `seen` (target to its receive ids) is the cell's: made
    once, with the ids of the aging writes, and given to every phase; this
    adds the phase's ids to it."""
    if not len(targets) == len(before) == len(after) or sorted(sent) != list(range(len(targets))):
        raise ValueError("targets, rows and writes are not of the same targets")
    out = []
    for t, target in enumerate(targets):
        old = seen.setdefault(t, set())
        if case == "A1":
            out += hot_row_problems(target, before[t], after[t], sent[t], old)
        else:
            out += target_problems(target, before[t], after[t], sent[t], CHANGING[case], old)
        old.update(w["receive_id"] for w in sent[t])
    return out


def population_problems(case, intended, rows, profile="full"):
    """The alerts of a cell against the constant: exactly TARGETS distinct
    intended ids (one for A1, 16 for the tiny profile), and the
    rows read from the database are those ids, in order, each once."""
    want = 1 if case == "A1" else {"full": TARGETS, "tiny": 16}[profile]
    out = []
    if len(intended) != want or len(set(intended)) != want:
        out.append(f"{len(set(intended))} distinct intended alerts of {len(intended)}, {want} wanted")
    got = [r.get("id") for r in rows]
    if len(set(got) - {None}) != want:
        out.append(f"{len(set(got) - {None})} distinct alerts in the database, {want} wanted")
    if got != list(intended):
        out.append("the rows are not the intended alerts in the intended order")
    return out


def depth_problems(rows, depth):
    """Every target's own number of history entries against the depth that
    the template is named for."""
    wrong = [r for r in rows if len(r.get("history") or []) != depth]
    return [f"{len(wrong)} of {len(rows)} targets do not have {depth} history entries: "
            + ", ".join(f"{r.get('id')} has {len(r.get('history') or [])}" for r in wrong[:3])] if wrong else []


def external_reading(out, count, depth):
    """(fraction external, size) of the targets, from one reading of them
    all, or ValueError when a target is missing or is not at the depth."""
    if out["rows"] != count:
        raise ValueError(f"{out['rows']} of {count} targets")
    if not out["depth"]["min"] == out["depth"]["max"] == depth:
        raise ValueError(f"the targets have {out['depth']['min']} to {out['depth']['max']} history entries, "
                         f"{depth} expected")
    return out["external"] / count, out["size"]


def untouched_problems(before, after):
    """Other alerts: the row count and a digest of every whole row that the
    cell does not write, before and after."""
    out = []
    if before["alerts"] != after["alerts"]:
        out.append(f"{after['alerts']} alerts, {before['alerts']} before: an alert was made or lost")
    if before["other_digest"] != after["other_digest"]:
        out.append("a row that the cell does not write changed")
    return out


def value(target, k):
    """The value of a target's k-th write in the C cells and FT: one fixed
    length, different from every earlier one, from every seeded value
    (those are a number below 100) and from every grown_value(), so a write
    always changes it, at whatever depth the template was grown to."""
    return f"v{k:04d}-{target:04d}"


def grown_value(target, k):
    """The value of a target's k-th grown history entry (the SQL growth of
    the pilot and of the Cm and C100 templates, and the real requests that
    it is compared with): the same length as value(), and never equal to it."""
    return f"g{k:04d}-{target:04d}"


def mid_depth(fractions, fallback=MID_FALLBACK):
    """The middle depth and why (Codex c3d30eab, 2). `fractions` gives for
    every depth from 1 to 99 the fraction of the population whose history is
    stored externally. It is the first depth from 2 to 99 whose fraction is
    at least one half while the depth before it is under one half. A
    fraction of exactly one half counts as reached. With no such crossing,
    also when depth 1 is already at or over one half, the fallback."""
    wanted = list(range(1, MID_LAST + 1))
    if sorted(fractions) != wanted:
        raise ValueError("every depth from 1 to 99 is needed")
    if any(not 0 <= f <= 1 for f in fractions.values()):
        raise ValueError("a fraction outside 0 to 1")
    if fractions[1] >= 0.5:
        return fallback, "depth 1 is already at or over one half"
    for d in range(MID_FIRST, MID_LAST + 1):
        if fractions[d - 1] < 0.5 <= fractions[d]:
            return d, "first crossing of one half from below"
    return fallback, "no crossing in 2 to 99"


def retention(before, after):
    """Of the targets whose history is external at the start: how many keep
    the same external value (its chunk id), how many lost it. Targets with
    an inline history at the start are counted apart. Both map a target to
    its chunk id, None for inline."""
    if set(before) != set(after):
        raise ValueError("the two maps are not of the same targets")
    external = [t for t in before if before[t] is not None]
    inline = [t for t in before if before[t] is None]
    same = sum(1 for t in external if after[t] == before[t])
    return {"targets": len(before), "external_start": len(external), "same_external_value": same,
            "new_external_value": sum(1 for t in external if after[t] not in (None, before[t])),
            "external_to_inline": sum(1 for t in external if after[t] is None),
            "inline_start": len(inline), "inline_to_external": sum(1 for t in inline if after[t] is not None)}


def start_blocks(ctids):
    """Distinct starting heap blocks of the targets (ctid text '(block,item)'),
    since targets can share a page."""
    blocks = set()
    for c in ctids:
        block, item = c.strip("()").split(",")
        blocks.add(int(block))
        if int(item) < 1:
            raise ValueError(f"not a tuple id: {c!r}")
    return {"targets": len(ctids), "distinct_blocks": len(blocks)}


# ---------------------------------------------------------------- self-test

def model_alert(i, depth, micro_ms, user="bench", timeout=86400, value="v0"):
    """A seeded row and its history of `depth` entries, newest first; the
    oldest is the 'new' entry the create made."""
    hist = []
    for k in range(depth):
        t = datetime.fromtimestamp((micro_ms - 1000 - k * 1000) / 1000, timezone.utc)
        hist.append({"id": f"seed-{i}-{k}", "event": "E", "severity": "major", "status": "open",
                     "value": value if k == 0 else f"old{k}", "text": "t", "type": "value" if k < depth - 1 else "new",
                     "update_time": t.isoformat(), "user": user, "timeout": timeout})
    return {"id": f"a{i}", "duplicate_count": 5, "value": hist[0]["value"], "status": "open", "event": "E",
            "severity": "major", "last_receive_id": f"seed-{i}-0", "history": hist}


def model_duplicate(row, w, target):
    """Alerta's duplicate of one target, as the source reads it."""
    new = copy.deepcopy(row)
    new["duplicate_count"] += 1
    new["value"], new["last_receive_id"] = w["value"], w["receive_id"]
    if new["history"][0]["value"] != w["value"]:
        new["history"] = ([{"id": w["receive_id"], "event": "E", "severity": "major", "status": "open",
                            "value": w["value"], "text": target["text"], "type": "value",
                            "update_time": datetime.fromtimestamp(w["create_ms"] / 1000, timezone.utc).isoformat(),
                            "user": target["user"], "timeout": target["timeout"]}] + new["history"])[:LIMIT]
    return new


def self_test():
    base = 1_764_000_000_000
    target = {"id": "a1", "event": "E", "severity": "major", "status": "open", "text": "t",
              "user": "bench", "timeout": 86400}
    for depth in (1, 3, 99, 100):
        seed = model_alert(1, depth, base)
        row, sent = copy.deepcopy(seed), []
        for k in range(5):
            w = {"value": f"n{k}", "receive_id": f"rcv-{k}", "create_ms": base + 10 + k}
            row = model_duplicate(row, w, target)
            sent.append(w)
        told = target_problems(target, seed, row, sent, True, set())
        assert told == [], told
        assert len(row["history"]) == min(LIMIT, depth + 5)
        assert row["history"][-1] == seed["history"][-1] if depth + 5 <= LIMIT else True
    # Changed copies, each of which must be caught.
    seed = model_alert(1, 3, base)
    sent, row = [], copy.deepcopy(seed)
    for k in range(4):
        w = {"value": f"n{k}", "receive_id": f"rcv-{k}", "create_ms": base + 10 + k}
        row = model_duplicate(row, w, target)
        sent.append(w)
    good = target_problems(target, seed, row, sent, True, set())
    assert good == [], good

    def changed(change):
        r, s, sd = copy.deepcopy(row), copy.deepcopy(sent), copy.deepcopy(seed)
        change(r, s, sd)
        return target_problems(target, sd, r, s, True, set())
    cases = {
        "an entry lost": lambda r, s, sd: r["history"].pop(1),
        "an entry extra": lambda r, s, sd: r["history"].insert(1, dict(r["history"][1])),
        "two entries swapped": lambda r, s, sd: r["history"].__setitem__(slice(0, 2), r["history"][1::-1]),
        "a wrong user": lambda r, s, sd: r["history"][0].__setitem__("user", "other"),
        "a wrong timeout": lambda r, s, sd: r["history"][1].__setitem__("timeout", 1),
        "a wrong severity": lambda r, s, sd: r["history"][0].__setitem__("severity", "minor"),
        "a wrong text": lambda r, s, sd: r["history"][0].__setitem__("text", "x"),
        "a wrong id": lambda r, s, sd: r["history"][0].__setitem__("id", "rcv-9"),
        "a wrong event": lambda r, s, sd: r["history"][0].__setitem__("event", "F"),
        "a wrong time": lambda r, s, sd: r["history"][0].__setitem__("update_time", "2026-01-01T00:00:00"),
        "an added entry of type status": lambda r, s, sd: r["history"][0].__setitem__("type", "status"),
        "an added entry of type new": lambda r, s, sd: r["history"][0].__setitem__("type", "new"),
        "the create's type changed": lambda r, s, sd: r["history"][-1].__setitem__("type", "value"),
        "a seed entry's value changed": lambda r, s, sd: r["history"][-1].__setitem__("value", "zz"),
        "a seed entry's time changed": lambda r, s, sd: r["history"][-2].__setitem__("update_time", "2020-01-01T00:00:00"),
        "a missing field": lambda r, s, sd: r["history"][0].pop("user"),
        "a wrong value": lambda r, s, sd: r.__setitem__("value", "other"),
        "a wrong status": lambda r, s, sd: r.__setitem__("status", "closed"),
        "a wrong duplicate count": lambda r, s, sd: r.__setitem__("duplicate_count", r["duplicate_count"] + 1),
        "a wrong last receive id": lambda r, s, sd: r.__setitem__("last_receive_id", "rcv-0"),
        "another alert's id": lambda r, s, sd: r.__setitem__("id", "a2"),
        "an event changed": lambda r, s, sd: r.__setitem__("event", "F"),
        "a receive id used twice": lambda r, s, sd: s[1].__setitem__("receive_id", s[0]["receive_id"]),
        "the seed's receive id used": lambda r, s, sd: s[0].__setitem__("receive_id", sd["last_receive_id"]),
        "a seed entry's id used": lambda r, s, sd: s[0].__setitem__("receive_id", sd["history"][-1]["id"]),
        "a value not changed": lambda r, s, sd: s[0].__setitem__("value", "v0"),
        "a time tie": lambda r, s, sd: s[1].__setitem__("create_ms", s[0]["create_ms"]),
        "a time before the seed": lambda r, s, sd: s[0].__setitem__("create_ms", base - 5000),
        "a seed with equal times": lambda r, s, sd: sd["history"][1].__setitem__(
            "update_time", sd["history"][0]["update_time"]),
        "a seed not newest first": lambda r, s, sd: sd["history"].reverse(),
        "a seed with no history": lambda r, s, sd: sd["history"].clear(),
        "a seed with null for history": lambda r, s, sd: sd.__setitem__("history", None),
        "a seed time that cannot be read": lambda r, s, sd: sd["history"][0].__setitem__("update_time", None),
        "a final row with no history": lambda r, s, sd: r["history"].clear(),
        "a final row with null for history": lambda r, s, sd: r.__setitem__("history", None),
        "a severity changed": lambda r, s, sd: r.__setitem__("severity", "minor"),
        "a write lost": lambda r, s, sd: s.pop(),
    }
    for name, change in cases.items():
        assert changed(change), f"not caught: {name}"

    # Two phases: the row after the warm-up is the measured phase's start.
    warmed = copy.deepcopy(seed)
    phase1 = [{"value": value(1, k), "receive_id": f"w-{k}", "create_ms": base + 10 + k} for k in range(2)]
    phase2 = [{"value": value(1, k), "receive_id": f"m-{k}", "create_ms": base + 20 + k} for k in range(2, 4)]
    for w in phase1:
        warmed = model_duplicate(warmed, w, target)
    assert target_problems(target, seed, warmed, phase1, True, set()) == []
    end = copy.deepcopy(warmed)
    for w in phase2:
        end = model_duplicate(end, w, target)
    told = target_problems(target, warmed, end, phase2, True, set())
    assert told == [], told
    reversed_end = copy.deepcopy(end)
    reversed_end["history"][0], reversed_end["history"][1] = reversed_end["history"][1], reversed_end["history"][0]
    assert target_problems(target, warmed, reversed_end, phase2, True, set())
    stale = copy.deepcopy(warmed)
    stale["value"] = "v0"  # the row's value not the newest entry's: refused as a start
    assert any("newest entry is not the row's" in m for m in seed_problems(stale))

    # The same checks by their own message (a changed copy above can be caught
    # by the history comparison alone).
    def says(words, change):
        return any(words in m for m in changed(change))
    assert says("not created later than write", cases["a time tie"])
    assert says("first write is not created later", cases["a time before the seed"])
    assert says("not strictly newest first", cases["a seed with equal times"])
    assert says("not strictly newest first", cases["a seed not newest first"])
    assert says("not fresh and distinct", cases["a receive id used twice"])
    assert says("not fresh and distinct", cases["the seed's receive id used"])
    assert says("not fresh and distinct", cases["a seed entry's id used"])
    assert says("does not change the value", cases["a value not changed"])
    assert says("history differs at entry", cases["a wrong timeout"])
    assert changed(cases["a seed with no history"]) == ["a1: an empty history"]
    assert changed(cases["a seed with null for history"]) == ["a1: an empty history"]
    assert says("cannot be read", cases["a seed time that cannot be read"])
    assert says("event or severity changed", cases["a severity changed"])
    assert says("event or severity changed", cases["an event changed"])
    used = {sent[1]["receive_id"]}  # of an earlier phase, in no history entry
    assert target_problems(target, seed, row, sent, True, used) == [
        "a1: a receive id of an earlier phase is used again"]

    assert any("101 starting entries" in m for m in seed_problems(model_alert(1, 101, base)))
    assert target_problems(target, seed, seed, [], True, set()) == []
    assert target_problems(target, seed, dict(seed, last_receive_id="z"), [], True, set()) == [
        "a1: last_receive_id changed with no write"]

    # The cut at 100: one more write drops the oldest.
    seed100 = model_alert(1, 100, base)
    row100 = model_duplicate(copy.deepcopy(seed100),
                             {"value": "n0", "receive_id": "rcv-0", "create_ms": base + 10}, target)
    ok_w = [{"value": "n0", "receive_id": "rcv-0", "create_ms": base + 10}]
    assert target_problems(target, seed100, row100, ok_w, True, set()) == []
    assert len(row100["history"]) == 100
    uncut = copy.deepcopy(row100)
    uncut["history"].append(dict(seed100["history"][-1]))
    assert target_problems(target, seed100, uncut, ok_w, True, set())

    # Fixed value: the history must not change; last_receive_id is the last answer's.
    fixed = copy.deepcopy(seed)
    fw = [{"value": "v0", "receive_id": f"f-{k}", "create_ms": base + 10 + k} for k in range(3)]
    for w in fw:
        fixed = model_duplicate(fixed, w, target)
    assert target_problems(target, seed, fixed, fw, False, set()) == []
    extra = copy.deepcopy(fixed)
    extra["history"].insert(0, dict(extra["history"][0], id="new", type="value"))
    assert target_problems(target, seed, extra, fw, False, set())

    # A fixed-value case in which another value was sent, and stored as Alerta
    # would: every part agrees with the write, and the case is still wrong.
    for values in (["v1"], ["v1", "v0"], ["v0", "v1"]):
        moved, ws = copy.deepcopy(seed), []
        for k, v in enumerate(values):
            ws.append({"value": v, "receive_id": f"f-{k}", "create_ms": base + 10 + k})
            moved = model_duplicate(moved, ws[-1], target)
        told = target_problems(target, seed, moved, ws, False, set())
        assert any("a fixed-value write sends another value" in m for m in told), told
        assert any("the history changed in a fixed-value case" in m for m in told), told
        if values[-1] != "v0":
            assert any("value or status is not the last" in m for m in told), told
        # Each alone: the sent values right and the row not, and the reverse.
        told = target_problems(target, seed, moved, [dict(w, value="v0") for w in ws], False, set())
        assert any("the history changed in a fixed-value case" in m for m in told), told
        assert any("a fixed-value write sends another value" in m for m in
                   target_problems(target, seed, fixed, [dict(w, value="v1") for w in fw], False, set()))
    late = [dict(w, create_ms=w["create_ms"] - 5000) for w in fw]
    assert any("first write is not created later" in m for m in
               target_problems(target, seed, fixed, late, False, set()))
    assert any("earlier phase" in m for m in target_problems(target, seed, fixed, fw, False, {"f-0"}))

    # A1: one hot row.
    hot = copy.deepcopy(seed)
    answers = []
    for k in range(6):
        w = {"value": "v0", "receive_id": f"hot-{k}", "create_ms": base + k}
        hot = model_duplicate(hot, w, target)
        answers.append({"status": 201, "alert_id": "a1", "receive_id": f"hot-{k}", "value": "v0"})
    shuffled = [answers[3], answers[0], answers[5], answers[1], answers[4], answers[2]]
    assert hot_row_problems(target, seed, hot, shuffled, set()) == []

    def a1(change, seen=()):
        r, a = copy.deepcopy(hot), copy.deepcopy(shuffled)
        change(r, a)
        return hot_row_problems(target, seed, r, a, seen)
    for name, change in {
            "a write lost": lambda r, a: a.pop(),
            "a count too high": lambda r, a: r.__setitem__("duplicate_count", r["duplicate_count"] + 1),
            "a receive id twice": lambda r, a: a[1].__setitem__("receive_id", a[0]["receive_id"]),
            "an old receive id": lambda r, a: a[0].__setitem__("receive_id", "seed-1-0"),
            "another alert's answer": lambda r, a: a[0].__setitem__("alert_id", "a2"),
            "lastReceiveId the alert's": lambda r, a: a[0].__setitem__("receive_id", "a1"),
            "a foreign last receive id": lambda r, a: r.__setitem__("last_receive_id", "zz"),
            "the seed's last receive id": lambda r, a: r.__setitem__("last_receive_id", "seed-1-0"),
            "a changed history": lambda r, a: r["history"].pop(),
            "a value changed": lambda r, a: a[0].__setitem__("value", "w"),
            "a row value changed": lambda r, a: r.__setitem__("value", "w"),
            "a status changed": lambda r, a: r.__setitem__("status", "closed")}.items():
        assert a1(change), f"A1 not caught: {name}"
    for name, change, words in (
            ("event", lambda r, a: r.__setitem__("event", "F"), "event or severity changed"),
            ("severity", lambda r, a: r.__setitem__("severity", "minor"), "event or severity changed"),
            ("row with no history", lambda r, a: r["history"].clear(), "history changed"),
            ("row with null for history", lambda r, a: r.__setitem__("history", None), "history changed"),
            ("value sent", lambda r, a: a[0].__setitem__("value", "w"), "fixed-value case: a value differs"),
            ("id", lambda r, a: r.__setitem__("id", "a2"), "id, status or value")):
        assert any(words in m for m in a1(change)), f"A1 {name}"
    # A measured answer with a warm-up receive id that is not the warm-up's
    # last one: it is in no history entry and not the row's id.
    assert a1(lambda r, a: None, {"hot-2"}) == ["A1: a receive id of an earlier phase is used again"]
    for none in ([], None):
        assert hot_row_problems(target, dict(seed, history=none), hot, shuffled, set()) == ["a1: an empty history"]
        assert target_problems(target, dict(seed, history=none), fixed, fw, False, set()) == ["a1: an empty history"]

    # The plan of a phase.
    assert [phase_rounds("C1", c, m) for c in (1, 8) for m in (False, True)] == [1, 1, 1, 2]
    assert [phase_rounds("FT", c, True) for c in (1, 8)] == [1, 1]
    assert [phase_rounds("A1", 8, m) * 8 for m in (False, True)] == [2000, 4000]
    assert [phase_rounds("A1", 8, m, "tiny") * 8 for m in (False, True)] == [16, 32]
    assert [phase_rounds("C1", 8, m, "tiny") for m in (False, True)] == [1, 2]
    for bad in (("A1", 1, True), ("FT", 8, False), ("C2", 8, True), ("B", 4, True),
                ("B", 8, True, "other")):
        try:
            phase_rounds(*bad)
            raise AssertionError(f"accepted: {bad}")
        except ValueError:
            pass
    ts = [{"id": f"a{i}", "value": "v0", "resource": f"r{i}", "event": "E", "environment": "P", "severity": "major",
           "service": ["w"], "text": "t", "timeout": 86400, "status": "open", "user": "bench"} for i in range(16)]
    start = base / 1000 + 0.5
    for case, n, clients in (("C1", 16, 4), ("C1", 15, 8), ("C1", 0, 8), ("C1", 1, 1), ("A1", 16, 8), ("A1", 16, 1)):
        try:
            phase_plan(case, clients, True, ts[:n], base, start)
            raise AssertionError(f"accepted: {case} {n} {clients}")
        except ValueError:
            pass
    warm = phase_plan("C1", 8, False, ts, base, start)
    plans = phase_plan("C1", 8, True, ts, next_base(warm), start + 9)
    assert [p["targets"] for p in plans] == [[2 * w, 2 * w + 1] for w in range(8)]
    assert plans[3]["ids"] == ["a6", "a7"] and plans[3]["planned"] == 4 and next_base(warm) == base + 2
    assert warm[3]["values"] == [[value(6, 0)], [value(7, 0)]]
    assert plans[3]["values"] == [[value(6, 1), value(6, 2)], [value(7, 1), value(7, 2)]]
    assert phase_plan("FT", 8, True, ts, base, start)[0]["values"] == [[value(0, 0)], [value(1, 0)]]
    fixed_plans = phase_plan("B", 8, True, ts, base, start)
    assert fixed_plans[3]["values"] == [["v0", "v0"]] * 2
    sent_file = json.loads(plans[3]["phase"])
    assert (sent_file["rounds"], sent_file["base_ms"]) == (2, base + 2)
    assert [t["resource"] for t in sent_file["targets"]] == ["r6", "r7"]
    assert [t["values"] for t in sent_file["targets"]] == plans[3]["values"]
    assert sorted(sent_file["targets"][0]) == ["environment", "event", "resource", "service", "severity",
                                               "text", "timeout", "values"]
    assert planned_requests(2, 2, 10) == [(0, 0, 10), (1, 0, 11), (0, 1, 12), (1, 1, 13)]

    def result_of(p, tag="m"):
        reqs = [[i, r, 201, 10 + 20 * k, 20 + 20 * k, p["ids"][i], f"{tag}-{p['number']}-{k}", ms]
                for k, (i, r, ms) in enumerate(planned_requests(len(p["targets"]), p["rounds"], p["base_ms"]))]
        return {"number": p["number"], "start_at": p["start_at"], "base_ms": p["base_ms"], "rounds": p["rounds"],
                "targets": len(p["targets"]), "planned": p["planned"], "phase_sha256": p["sha256"],
                "ready_us": -5000, "anchor_us": 5, "closed_after": None, "requests": reqs}
    results = [result_of(p) for p in plans]
    assert phase_problems(plans, results, 16, warm) == [], phase_problems(plans, results, 16, warm)

    def told(words, change, **kw):
        ps, rs = copy.deepcopy(plans), copy.deepcopy(results)
        change(ps, rs)
        found = phase_problems(ps, rs, kw.get("count", 16), kw.get("previous", warm))
        assert any(words in m for m in found), (words, found)
        return found

    def shorter(ps, rs):  # two rounds planned; a report of one that agrees with itself in every field
        rs[2].update(rounds=1, planned=2, requests=rs[2]["requests"][:2])
    found = told("rounds is 1, the plan says 2", shorter)
    for words in ("planned is 2, the plan says 4", "2 requests, 4 planned", "not the planned sequence"):
        assert any(words in m for m in found), found

    def shifted(ps, rs):  # the base and every createTime moved together
        rs[2]["base_ms"] += 7
        for r in rs[2]["requests"]:
            r[7] += 7
    found = told("base_ms is", shifted)
    assert any("not the planned sequence" in m for m in found), found

    def fewer_targets(ps, rs):
        rs[2].update(targets=1, planned=2, requests=[r for r in rs[2]["requests"] if r[0] == 0])
    told("targets is 1, the plan says 2", fewer_targets)

    def other_writer(ps, rs):  # two writers' results under each other's number
        rs[2]["number"], rs[3]["number"] = 3, 2
    told("answer is not the target's alert", other_writer)
    told("phase_sha256 is", other_writer)

    def put(n, key, v):
        return lambda ps, rs: rs[n].__setitem__(key, v)

    def req(n, k, at, v):
        return lambda ps, rs: rs[n]["requests"][k].__setitem__(at, v)
    for words, change in (
            ("start_at is", put(1, "start_at", start)),
            ("phase_sha256 is", put(1, "phase_sha256", "0" * 64)),
            ("planned is 5", put(1, "planned", 5)),
            ("rounds is 3", put(1, "rounds", 3)),
            ("base_ms is", put(1, "base_ms", base)),
            ("not ready at the start", put(1, "ready_us", 0)),
            ("closed the connection after request 1", put(1, "closed_after", 1)),
            ("closed the connection after request 0", put(1, "closed_after", 0)),
            ("results of writers", lambda ps, rs: rs.pop()),
            ("results of writers", lambda ps, rs: rs.append(copy.deepcopy(rs[0]))),
            ("results of writers", put(7, "number", 8)),
            ("the plan's writers are", lambda ps, rs: ps[3].__setitem__("number", 2)),
            ("overlap or leave a target out", lambda ps, rs: ps[1].__setitem__("targets", [0, 1])),
            ("overlap or leave a target out", lambda ps, rs: ps.pop()),
            ("3 requests, 4 planned", lambda ps, rs: rs[0]["requests"].pop()),
            ("status 500", req(0, 1, 2, 500)), ("answer is not the target's alert", req(0, 1, 5, "zz")),
            ("answer is not the target's alert", req(0, 1, 0, 9)),
            ("no lastReceiveId", req(0, 1, 6, None)), ("the alert's own id", req(0, 1, 6, "a1")),
            ("ends before it starts", req(0, 1, 4, 25)),
            ("before the last one ended", req(0, 1, 3, 19)), ("before the start", req(0, 0, 3, -1)),
            ("not the planned sequence", req(0, 1, 7, base)), ("not the planned sequence", req(0, 2, 1, 0)),
            ("not the planned sequence", lambda ps, rs: rs[0]["requests"].reverse())):
        told(words, change)
    told("overlap or leave a target out", lambda ps, rs: None, count=24)
    assert any("number is 3, the plan says 2" in m for m in answers_problems(plans[2], results[3]))
    told("not later than every createTime", lambda ps, rs: ps[0].__setitem__("base_ms", base + 1))
    # One target written twice, another never, the count unchanged.
    told("not the planned sequence", lambda ps, rs: rs[0]["requests"].__setitem__(
        1, [*rs[0]["requests"][0][:3], 30, 40, "a0", "u", base + 2]))
    assert {(p["profile"], p["measured"]) for p in plans} == {("full", True)}
    assert {(p["profile"], p["measured"]) for p in phase_plan("B", 8, False, ts, base, start, "tiny")} == {
        ("tiny", False)}
    small = phase_plan("A1", 8, False, ts[:1], base, start, "tiny")
    assert [p["values"] for p in small] == [[["v0", "v0"]]] * 8
    assert phase_problems(small, [result_of(p) for p in small], 1) == []
    # The population: the constant, not the length of what was read.
    many = [f"a{i}" for i in range(TARGETS)]
    as_rows = [{"id": i} for i in many]
    assert TARGETS == 2000 and population_problems("B", many, as_rows) == []
    assert population_problems("A1", many[:1], as_rows[:1]) == []
    assert population_problems("C1", many[:16], as_rows[:16], "tiny") == []
    for n, words in ((1999, "1999 distinct intended"), (16, "16 distinct intended"), (0, "0 distinct intended")):
        assert any(words in m for m in population_problems("B", many[:n], as_rows[:n]))
        assert any("in the database, 2000 wanted" in m for m in population_problems("B", many[:n], as_rows[:n]))
    twice = [*many[:-1], many[0]]
    assert any("1999 distinct intended alerts of 2000" in m for m in
               population_problems("B", twice, [{"id": i} for i in twice]))
    assert population_problems("B", [*many, many[0]], [*as_rows, as_rows[0]])
    for rows, words in ((as_rows[::-1], "intended order"), ([*as_rows[1:], {"id": None}], "1999 distinct alerts"),
                        ([*as_rows[1:], {}], "1999 distinct alerts"), ([*as_rows[1:], {"id": "x"}], "intended order")):
        assert any(words in m for m in population_problems("B", many, rows)), words
    hot_plans = phase_plan("A1", 8, True, ts[:1], base, start)
    hot_results = [result_of(p) for p in hot_plans]
    assert phase_problems(hot_plans, hot_results, 1) == []
    # A1 with one writer fewer, in the plan and the results alike: the one
    # target still has a writer, so only the number of writers shows it.
    assert any("the plan's writers are" in m for m in phase_problems(hot_plans[:7], hot_results[:7], 1))
    assert any("the plan's writers are" in m for m in phase_problems([], [], 0))
    for bad, n in ((hot_plans, 2), ([*hot_plans[:7], dict(hot_plans[7], targets=[1])], 1)):
        assert any("one target alone" in m for m in phase_problems(bad, hot_results, n))

    # A whole cell of two phases through every step, for a changing, a fixed
    # and the one-row case: plan, results, accepted writes, rows, seen ids.
    for case, count in (("C1", 16), ("B", 16), ("A1", 1)):
        mine = ts[:count]
        rows = [dict(model_alert(i, 1, base), severity="major") for i in range(count)]
        seen, w_plans = {}, phase_plan(case, 8, False, mine, base + 10, start)
        m_plans = phase_plan(case, 8, True, mine, next_base(w_plans), start + 9)
        states = [rows]
        joined = []
        for ps, tag in ((w_plans, "w"), (m_plans, "m")):
            rs = [result_of(p, tag) for p in ps]
            assert phase_problems(ps, rs, count, None if tag == "w" else w_plans) == []
            joined.append(accepted(ps, rs))
            after = copy.deepcopy(states[-1])
            for t, ws in joined[-1].items():
                for w in ws:
                    after[t] = model_duplicate(after[t], w, mine[t])
            states.append(after)
        got = rows_problems(case, mine, states[0], states[1], joined[0], seen)
        assert got == [], got
        fresh = copy.deepcopy(seen)
        got = rows_problems(case, mine, states[1], states[2], joined[1], seen)
        assert got == [], got
        assert sum(len(v) for v in seen.values()) == sum(p["planned"] for p in w_plans + m_plans)
        assert len(joined[1][0]) == (4000 if case == "A1" else 2)
        # The warm-up's first receive id comes back in the measured phase.
        again = copy.deepcopy(joined[1])
        again[0][0]["receive_id"] = joined[0][0][0]["receive_id"]
        assert any("earlier phase" in m for m in
                   rows_problems(case, mine, states[1], states[2], again, copy.deepcopy(fresh)))
        for args in ((mine, states[1][1:], states[2], joined[1]), (mine, states[1], states[2], {})):
            try:
                rows_problems(case, *args, {})
                raise AssertionError("accepted")
            except ValueError:
                pass
    assert [w["value"] for w in accepted(plans, results)[6]] == [value(6, 1), value(6, 2)]
    assert [w["create_ms"] for w in accepted(plans, results)[6]] == [base + 2, base + 4]
    assert [w["receive_id"] for w in accepted(plans, results)[7]] == ["m-3-1", "m-3-3"]
    for spoil in (lambda rs: rs[0]["requests"].pop(), lambda rs: rs[0]["requests"][0].__setitem__(2, 500),
                  lambda rs: rs[0]["requests"][0].__setitem__(7, 0), lambda rs: rs[0]["requests"].reverse()):
        rs = copy.deepcopy(results)
        spoil(rs)
        try:
            accepted(plans, rs)
            raise AssertionError("accepted")
        except ValueError:
            pass
    untouched = {"alerts": 10, "other_digest": "x"}
    assert untouched_problems(untouched, dict(untouched)) == []
    assert untouched_problems(untouched, dict(untouched, alerts=11))
    assert untouched_problems(untouched, dict(untouched, other_digest="y"))

    # The value sequence: fixed length, each differs from the one before and from the seed.
    vs = [value(7, k) for k in range(200)]
    assert len(set(vs)) == 200 and {len(v) for v in vs} == {10} and vs[0] == "v0000-0007"
    assert all(v not in {str(n) for n in range(100)} for v in vs) and value(8, 0) != value(7, 0)

    # A grown history never holds a cell's value: depth 2 is the hardest, where
    # its newest entry has the first index, as the cell's first write has.
    assert not {grown_value(7, k) for k in range(200)} & set(vs)
    assert {len(grown_value(7, k)) for k in range(200)} == {10} and grown_value(8, 0) != grown_value(7, 0)
    for depth in (2, 50, 100):
        grown = model_alert(0, depth, base, value=grown_value(0, depth - 2))
        cell = phase_plan("Cm", 8, False, [dict(ts[0], value=grown["value"]), *ts[1:]], base + 10, start)
        first = {"value": cell[0]["values"][0][0], "receive_id": "w-0", "create_ms": base + 10}
        assert target_problems(ts[0], dict(grown, id="a0"), model_duplicate(dict(grown, id="a0"), first, ts[0]),
                               [first], True, set()) == []

    # The plan and the client agree on every request of every writer: the
    # phase file is accepted, and the client's own order is the planned one.
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "write_client.py")
    spec = importlib.util.spec_from_file_location("write_client", path)
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    for case, clients, measured, profile in [
            (c, n, m, pr) for c in CHANGING for n in (1, 8) for m in (False, True) for pr in A1_ROUNDS
            if (c, n) != ("A1", 1) and (c, m) != ("FT", False)]:
        for p in phase_plan(case, clients, measured, ts[:1] if case == "A1" else ts, base, start, profile):
            phase = json.loads(p["phase"])
            client.check_phase(phase)
            mine = list(client.order(phase["targets"], phase["rounds"], phase["base_ms"]))
            wanted = planned_requests(len(p["targets"]), p["rounds"], p["base_ms"])
            assert [(i, r, ms) for i, r, _, ms in mine] == wanted
            assert [v for _, _, v, _ in mine] == [p["values"][i][r] for i, r, _ in wanted]
            for i, t in enumerate(p["targets"]):
                sent_body = json.loads(client.body(phase["targets"][i], "x", base))
                assert all(sent_body[f] == ts[t][f] for f in ("resource", "event", "environment", "severity",
                                                              "service", "text", "timeout"))

    # The middle depth.
    flat = {d: 0.0 for d in range(1, 100)}
    assert mid_depth(flat) == (50, "no crossing in 2 to 99")
    up = {**flat, **{d: 1.0 for d in range(20, 100)}}
    assert mid_depth(up) == (20, "first crossing of one half from below")
    assert mid_depth({**flat, **{d: 0.5 for d in range(40, 100)}})[0] == 40   # exactly one half counts
    assert mid_depth({**flat, **{d: 0.49 for d in range(40, 100)}})[0] == 50
    assert mid_depth({d: 1.0 for d in range(1, 100)}) == (50, "depth 1 is already at or over one half")
    fall = dict(flat)
    fall.update({d: 1.0 for d in range(10, 20)})  # rises, falls, rises again
    fall.update({d: 1.0 for d in range(60, 100)})
    assert mid_depth(fall) == (10, "first crossing of one half from below")
    for bad in ({d: 0.0 for d in range(1, 99)}, {**flat, **{0: 0.0}}, {**flat, **{50: 1.5}}):
        try:
            mid_depth(bad)
            raise AssertionError("accepted")
        except ValueError:
            pass

    # External values and starting blocks.
    r = retention({"a": 7, "b": 8, "c": None, "d": 9, "e": None},
                  {"a": 7, "b": 11, "c": 3, "d": None, "e": None})
    assert r == {"targets": 5, "external_start": 3, "same_external_value": 1, "new_external_value": 1,
                 "external_to_inline": 1, "inline_start": 2, "inline_to_external": 1}, r
    try:
        retention({"a": 1}, {"b": 1})
        raise AssertionError("accepted")
    except ValueError:
        pass
    try:
        start_blocks(["(4,0)"])
        raise AssertionError("accepted")
    except ValueError:
        pass
    assert start_blocks(["(4,1)", "(4,2)", "(5,1)"]) == {"targets": 3, "distinct_blocks": 2}
    # The depth of every target, and the one reading of all of them.
    deep = [{"id": f"a{i}", "history": [{}] * 3} for i in range(4)]
    assert depth_problems(deep, 3) == [] and depth_problems([], 3) == []
    for change in ([{}] * 2, [{}] * 4, [], None):
        told = depth_problems(deep[:2] + [dict(deep[2], history=change)] + deep[3:], 3)
        assert told == [f"1 of 4 targets do not have 3 history entries: a2 has {len(change or [])}"], told
    assert depth_problems(deep, 4)[0].startswith("4 of 4 targets")
    reading = {"rows": 4, "external": 3, "size": {"min": 1}, "depth": {"min": 3, "max": 3}}
    assert external_reading(reading, 4, 3) == (0.75, {"min": 1})
    for change, count, depth in (({}, 5, 3), ({}, 4, 2), ({"rows": 3}, 4, 3), ({"depth": {"min": 2, "max": 3}}, 4, 3),
                                 ({"depth": {"min": 3, "max": 4}}, 4, 3),
                                 ({"depth": {"min": None, "max": None}}, 4, 3)):
        try:
            external_reading({**reading, **change}, count, depth)
            raise AssertionError(f"accepted: {change}")
        except ValueError:
            pass
    assert "row_md5" in ROW_FIELDS and set(ROW_FIELDS) < set(TARGET_FIELDS)
    # A time with an offset is that time; one without is UTC. A value that is
    # already the newest adds no entry, between two that do.
    assert micros("1970-01-01T01:00:00+01:00") == 0 == micros("1970-01-01T00:00:00")
    row = model_alert(1, 1, base)
    target = {"event": "E", "severity": "major", "status": "open", "text": "t", "user": "bench", "timeout": 1}
    sent = [{"value": v, "receive_id": f"w{k}", "create_ms": base + k} for k, v in enumerate(("x", "x", "y"))]
    assert [e[0] for e in expected_history(target, row["history"], sent)] == ["w2", "w0", "seed-1-0"]
    print("write_checks self-test: passed")


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--self-test"]):
        raise SystemExit(__doc__)
    self_test()
