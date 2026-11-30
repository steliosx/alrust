"""Pure checks of the write case W1 (docs/performance/write-case-pilot-plan.md).

Each takes rows as the database gives them and the requests as write_client.py
sent them; nothing here reads a server. `--self-test` runs a small model of
Alerta's duplicate (alert.py 285-336, base.py 223-234) and shows that each of a
list of changed copies is caught.

Standard library only; run with `python3 -I`.
"""

import copy
import sys
from datetime import datetime, timezone

HISTORY_FIELDS = ("id", "event", "severity", "status", "value", "text", "type",
                  "update_time", "user", "timeout")
LIMIT = 100          # Alerta's HISTORY_LIMIT
MID_FALLBACK = 50
MID_FIRST, MID_LAST = 2, 99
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
    times = [micros(h.get("update_time")) for h in history]
    out = []
    if not history or any(t is None for t in times):
        return [f"{target['id']}: an empty history or a time that cannot be read"]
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


def target_problems(target, seed_row, row, sent, changing):
    """What is wrong with one serial target after `sent`, its accepted writes
    in the order of its one writer. `seed_row` and `row` are the same alert
    before and after. `changing`: every value differs from the one before."""
    name, out = target["id"], []
    if changing:
        last = seed_row["history"][0]["value"]
        for k, w in enumerate(sent):
            if w["value"] == last:
                out.append(f"{name}: write {k} does not change the value (the plan is wrong)")
            last = w["value"]
    out += seed_problems(seed_row)
    for k, (a, b) in enumerate(zip(sent, sent[1:])):
        if b["create_ms"] <= a["create_ms"]:
            out.append(f"{name}: write {k + 1} is not created later than write {k}")
    newest = micros(seed_row["history"][0]["update_time"])
    if changing and sent and newest is not None and sent[0]["create_ms"] * 1000 <= newest:
        out.append(f"{name}: the first write is not created later than the newest seed entry")
    ids = [w["receive_id"] for w in sent]
    old = {seed_row["last_receive_id"]} | {h.get("id") for h in seed_row["history"]}
    if None in ids or len(set(ids)) != len(ids) or old & set(ids):
        out.append(f"{name}: receive ids are not fresh and distinct")
    if row["id"] != target["id"]:
        out.append(f"{name}: the row's id is {row['id']!r}")
    want = expected_history(target, seed_row["history"], sent)
    got = [entry(h) for h in row["history"]]
    if got != want:
        k = next((i for i, (a, b) in enumerate(zip(got, want)) if a != b), min(len(got), len(want)))
        field = next((f for f, a, b in zip(HISTORY_FIELDS, *(
            (got[k], want[k]) if k < min(len(got), len(want)) else ((), ()))) if a != b), "length")
        out.append(f"{name}: history differs at entry {k} ({field}); {len(got)} entries, {len(want)} expected")
    value = sent[-1]["value"] if sent else seed_row["value"]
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


def hot_row_problems(target, seed_row, row, answers):
    """A1: many writers, one row, fixed value. `answers` are all accepted
    writes in any order, each {status, alert_id, receive_id, value}. No
    order is claimed."""
    out = []
    ids = [a["receive_id"] for a in answers]
    old = {seed_row["last_receive_id"]} | {h.get("id") for h in seed_row["history"]}
    if None in ids or len(set(ids)) != len(ids) or old & set(ids):
        out.append("receive ids are not fresh and distinct")
    if any(a["alert_id"] != target["id"] for a in answers):
        out.append("an answer is not the target's alert")
    if any(a["receive_id"] == a["alert_id"] for a in answers):
        out.append("an answer's lastReceiveId is the alert's own id")
    if any(a["value"] != seed_row["history"][0]["value"] for a in answers):
        out.append("A1 is a fixed-value case: a value differs from the target's")
    if [entry(h) for h in row["history"]] != [entry(h) for h in seed_row["history"]]:
        out.append("the history changed in a fixed-value case")
    if row["duplicate_count"] - seed_row["duplicate_count"] != len(answers):
        out.append(f"duplicate_count grew by {row['duplicate_count'] - seed_row['duplicate_count']}, "
                   f"{len(answers)} accepted")
    if answers and row["last_receive_id"] not in set(ids):
        out.append("the row's last_receive_id is not one of the answers")
    if row["id"] != target["id"] or row["status"] != target["status"] or row["value"] != seed_row["value"]:
        out.append("the row's id, status or value is not the target's")
    return out


def planned_requests(targets, rounds, base_ms):
    """(target, round, createTime ms) of every request of one writer, in
    sending order: each target once per round, the order of the targets."""
    return [(i, r, base_ms + r * targets + i) for r in range(rounds) for i in range(targets)]


def answers_problems(phase_targets, writer, rows_by_index):
    """Every request of one writer answered 201 with its target's id, in
    exactly the planned sequence of (target, round, createTime), so each
    target is written the planned number of times in the planned order.
    `rows_by_index` gives each target's alert id."""
    out = []
    plan = planned_requests(len(phase_targets), writer["rounds"], writer["base_ms"])
    if writer["planned"] != len(plan) or len(writer["requests"]) != len(plan):
        out.append(f"writer {writer['number']}: {len(writer['requests'])} requests, {len(plan)} planned")
    if [(r[0], r[1], r[7]) for r in writer["requests"]] != plan:
        out.append(f"writer {writer['number']}: the requests are not the planned sequence of target, round and createTime")
    for i, rnd, status, t0, t1, ident, receive, ms in writer["requests"]:
        if status != 201:
            out.append(f"writer {writer['number']} target {i} round {rnd}: status {status}")
        elif ident != rows_by_index[i]:
            out.append(f"writer {writer['number']} target {i} round {rnd}: answer is not the target's alert")
        elif receive is None:
            out.append(f"writer {writer['number']} target {i} round {rnd}: no lastReceiveId in the answer")
        elif receive == ident:
            out.append(f"writer {writer['number']} target {i} round {rnd}: lastReceiveId is the alert's own id")
        if t1 < t0:
            out.append(f"writer {writer['number']}: a request ends before it starts")
    return out


def untouched_problems(before, after):
    """Other alerts: the row count and a digest of every row that is not a
    target, before and after."""
    out = []
    if before["alerts"] != after["alerts"]:
        out.append(f"{after['alerts']} alerts, {before['alerts']} before: an alert was made or lost")
    if before["other_digest"] != after["other_digest"]:
        out.append("a row that is not a target changed")
    return out


def value(target, k):
    """The value of a target's k-th write in the C cells and the pilot: one
    fixed length, different from every earlier one and from every seeded
    value (those are a number below 100), so a write always changes it."""
    return f"v{k:04d}-{target:04d}"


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
        assert target_problems(target, seed, row, sent, True) == [], target_problems(target, seed, row, sent, True)
        assert len(row["history"]) == min(LIMIT, depth + 5)
        assert row["history"][-1] == seed["history"][-1] if depth + 5 <= LIMIT else True
    # Changed copies, each of which must be caught.
    seed = model_alert(1, 3, base)
    sent, row = [], copy.deepcopy(seed)
    for k in range(4):
        w = {"value": f"n{k}", "receive_id": f"rcv-{k}", "create_ms": base + 10 + k}
        row = model_duplicate(row, w, target)
        sent.append(w)
    good = target_problems(target, seed, row, sent, True)
    assert good == [], good

    def changed(change):
        r, s, sd = copy.deepcopy(row), copy.deepcopy(sent), copy.deepcopy(seed)
        change(r, s, sd)
        return target_problems(target, sd, r, s, True)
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
        "a seed with no history": lambda r, s, sd: sd["history"].clear() or sd["history"].append(
            {"update_time": None, "value": "v0", "status": "open"}),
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
    assert target_problems(target, seed, warmed, phase1, True) == []
    end = copy.deepcopy(warmed)
    for w in phase2:
        end = model_duplicate(end, w, target)
    assert target_problems(target, warmed, end, phase2, True) == [], target_problems(target, warmed, end, phase2, True)
    reversed_end = copy.deepcopy(end)
    reversed_end["history"][0], reversed_end["history"][1] = reversed_end["history"][1], reversed_end["history"][0]
    assert target_problems(target, warmed, reversed_end, phase2, True)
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

    # The cut at 100: one more write drops the oldest.
    seed100 = model_alert(1, 100, base)
    row100 = model_duplicate(copy.deepcopy(seed100),
                             {"value": "n0", "receive_id": "rcv-0", "create_ms": base + 10}, target)
    ok_w = [{"value": "n0", "receive_id": "rcv-0", "create_ms": base + 10}]
    assert target_problems(target, seed100, row100, ok_w, True) == []
    assert len(row100["history"]) == 100
    uncut = copy.deepcopy(row100)
    uncut["history"].append(dict(seed100["history"][-1]))
    assert target_problems(target, seed100, uncut, ok_w, True)

    # Fixed value: the history must not change; last_receive_id is the last answer's.
    fixed = copy.deepcopy(seed)
    fw = [{"value": "v0", "receive_id": f"f-{k}", "create_ms": base + 10 + k} for k in range(3)]
    for w in fw:
        fixed = model_duplicate(fixed, w, target)
    assert target_problems(target, seed, fixed, fw, False) == []
    extra = copy.deepcopy(fixed)
    extra["history"].insert(0, dict(extra["history"][0], id="new", type="value"))
    assert target_problems(target, seed, extra, fw, False)

    # A1: one hot row.
    hot = copy.deepcopy(seed)
    answers = []
    for k in range(6):
        w = {"value": "v0", "receive_id": f"hot-{k}", "create_ms": base + k}
        hot = model_duplicate(hot, w, target)
        answers.append({"status": 201, "alert_id": "a1", "receive_id": f"hot-{k}", "value": "v0"})
    shuffled = [answers[3], answers[0], answers[5], answers[1], answers[4], answers[2]]
    assert hot_row_problems(target, seed, hot, shuffled) == []

    def a1(change):
        r, a = copy.deepcopy(hot), copy.deepcopy(shuffled)
        change(r, a)
        return hot_row_problems(target, seed, r, a)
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

    # Answers of one writer.
    targets = [{"resource": "r0"}, {"resource": "r1"}]
    reqs = [[i, r, 201, 10, 20, f"a{i}", f"u-{i}-{r}", base + r * 2 + i] for r in range(2) for i in range(2)]
    writer = {"number": 0, "rounds": 2, "base_ms": base, "planned": 4, "requests": reqs}
    ids = {0: "a0", 1: "a1"}
    assert planned_requests(2, 2, 10) == [(0, 0, 10), (1, 0, 11), (0, 1, 12), (1, 1, 13)]
    # The sequence itself is checked: one target written twice, another never, the count unchanged.
    swapped = copy.deepcopy(reqs)
    swapped[1] = [*swapped[0][:5], "a0", "u-x", swapped[0][7]]
    for bad in (dict(writer, requests=swapped), dict(writer, requests=[reqs[1], reqs[0], *reqs[2:]]),
                dict(writer, requests=[[*r[:7], r[7] + 5] for r in reqs]),
                dict(writer, requests=[*reqs[:2], [*reqs[2][:1], 0, *reqs[2][2:]], reqs[3]])):
        assert any("planned sequence" in m for m in answers_problems(targets, bad, ids)), bad
    assert answers_problems(targets, writer, ids) == []
    for bad in (dict(writer, requests=reqs[:-1]),
                dict(writer, requests=[r[:2] + [500] + r[3:] for r in reqs]),
                dict(writer, requests=[[*reqs[0][:5], "zz", "u", base]] + reqs[1:]),
                dict(writer, requests=[[*reqs[0][:6], None, base]] + reqs[1:]),
                dict(writer, requests=[[*reqs[0][:6], "a0", base]] + reqs[1:]),
                dict(writer, requests=[[*reqs[0][:4], 5, "a0", "u", base]] + reqs[1:])):
        assert answers_problems(targets, bad, ids), bad
    untouched = {"alerts": 10, "other_digest": "x"}
    assert untouched_problems(untouched, dict(untouched)) == []
    assert untouched_problems(untouched, dict(untouched, alerts=11))
    assert untouched_problems(untouched, dict(untouched, other_digest="y"))

    # The value sequence: fixed length, each differs from the one before and from the seed.
    vs = [value(7, k) for k in range(200)]
    assert len(set(vs)) == 200 and {len(v) for v in vs} == {10} and vs[0] == "v0000-0007"
    assert all(v not in {str(n) for n in range(100)} for v in vs) and value(8, 0) != value(7, 0)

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
    assert start_blocks(["(4,1)", "(4,2)", "(5,1)"]) == {"targets": 3, "distinct_blocks": 2}
    print("write_checks self-test: passed")


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--self-test"]):
        raise SystemExit(__doc__)
    self_test()
