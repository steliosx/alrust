"""The write case W1: the order of work and its rules (no server here).

The plan is docs/performance/write-case-pilot-plan.md. Everything that talks
to PostgreSQL, pgbouncer, Alerta or a process is in write_ops.py; which
database a stage may touch is in write_db.py; this file has the order in which
it is called, the rules that score a cell, and a self-test that runs the order
on a model. The self-test shows the order of work and the rules. It does not
show that a line of write_ops.py works.

Stages, each refused without --agreed <the checked-out commit> and with a
changed file in the checkout, so a run names the exact source that was
agreed. No workflow starts any of them.
  check   correctness only, on 16 targets of 1,000 alerts: the fixture, the
          growth to depth 3 against two real requests, the aging, and five
          cells (tiny_requests() lists every request after the seed). No counters and no
          waits for them. It is never scored. Limit: 240 s, then 60 s for the
          cleanup, then every process that it started is killed.
  pilot   the middle depth, on 2,000 targets of 100,000 alerts; writes
          pilot.json.
  cells   the cells, or the named ones. Needs the pilot.json of a complete
          pilot of the same commit: the middle depth is an input and is never
          chosen here.

A cell: one writable copy of a frozen template, always the same name, one at
a time. Its pool is held (pgbouncer KILL) and its backends are gone before it
is dropped, and the hold is released only when the next copy of that name
exists. If a copy cannot be shown to be gone, no further cell starts. A
database of the same name that another session made is never touched, and
each stage needs a fresh cluster (its seeds stay).

Standard library only; run with `python3 -I`.
Arguments: <out directory> --stage check|pilot|cells --agreed <commit>
             [--pilot pilot.json] [--cells name,name,...]
  or: --self-test
"""

import argparse
import contextlib
import copy
import hashlib
import json
import os
import signal
import statistics
import sys
import time
from pathlib import Path

# `python3 -I` leaves the script's directory off the path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import write_checks as wc  # noqa: E402
import write_db  # noqa: E402

ROWS = {"full": 100000, "tiny": 1000}
SEED_POSTS = 1000       # bench_compare.SEED_ALERTS; the rest of the full table is made in SQL
TARGET_COUNT = {"full": wc.TARGETS, "tiny": 16}
REPS = {"full": 3, "tiny": 1}
AGING = ("B", 8, True)  # two whole rounds of fixed-value duplicates
UPDATES_PER_WRITE = 3   # dedup_alert, update_tags, update_attributes
SETTLE_S = 11.0         # an idle backend flushes about 10 s after its last transaction
SETTLE_LIMIT_S = 20.0
LEAD_S = 2.0            # below the 5 s that gunicorn 27.0.1 (gthread) waits for a new connection's first byte
STAGE_LIMITS = {"check": (240, 60), "pilot": (2400, 120), "cells": (3900, 180)}
# Requests of one cell of the full set, (before the measured round, measured): constants
# that score() compares with what was planned and with what was answered.
FULL_REQUESTS = {("A1", 8): (2000, 4000), ("B", 8): (2000, 4000), ("C1", 8): (2000, 4000),
                 ("Cm", 8): (2000, 4000), ("C100", 8): (2000, 4000), ("B", 1): (2000, 2000),
                 ("C1", 1): (2000, 2000), ("FT", 8): (400, 2000), ("FT", 1): (400, 2000)}
# FT's phase before the measured one: 8 clients, reads only, rounds per client.
READS, READ_CLIENTS = {"full": 50, "tiny": 2}, 8
SET = [("A1", 8, "aged1"), ("B", 8, "aged1"), ("C1", 8, "aged1"), ("Cm", 8, "agedm"), ("C100", 8, "aged100"),
       ("B", 1, "aged1"), ("C1", 1, "aged1"), ("C1", 8, "fresh"), ("FT", 8, "fresh"), ("FT", 1, "fresh")]
TINY_SET = [("B", 8, "aged1"), ("C1", 8, "fresh"), ("FT", 8, "fresh"), ("B", 1, "aged1"), ("A1", 8, "aged1")]
# The columns of `alerts` by what one duplicate does to them (the plan).
NOT_WRITTEN = ("id", "resource", "event", "environment", "severity", "correlate", "group", "origin", "type",
               "create_time", "customer", "previous_severity", "trend_indication", "receive_time", "update_time")
WRITTEN_EQUAL = ("status", "service", "value", "text", "timeout", "raw_data", "repeat", "duplicate_count",
                 "attributes")
APART = ("tags", "history", "last_receive_id", "last_receive_time")


class SuiteStop(Exception):
    """No further cell may start."""


class Overrun(BaseException):
    """The stage's time is over. Not an Exception: a cell's own handler must not keep it."""


class Deadline:
    """The stage's limit, then a limit for the cleanup. The first expiry
    raises Overrun in the main thread; the second calls `last`, which ends
    the process."""

    def __init__(self, limit_s, cleanup_s, last):
        self.limit_s, self.cleanup_s, self.last, self.expired = limit_s, cleanup_s, last, False

    def __enter__(self):
        self.old = signal.signal(signal.SIGALRM, self.fire)
        signal.setitimer(signal.ITIMER_REAL, self.limit_s)
        return self

    def cleanup(self):
        """From here on the limit of the cleanup holds, and nothing is raised:
        the next expiry ends the process."""
        if not self.expired:
            self.expired = True
            signal.setitimer(signal.ITIMER_REAL, self.cleanup_s)

    def fire(self, *_):
        if self.expired:
            self.last()
            return
        self.expired = True
        signal.setitimer(signal.ITIMER_REAL, self.cleanup_s)
        raise Overrun(f"over {self.limit_s} s")

    def __exit__(self, *_):
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, self.old)


# ------------------------------------------------------------ what is planned

def cell_name(case, clients, template, rep):
    return f"{case}-c{clients}-{template}-r{rep}"


def cell_set(profile):
    """Every cell of a profile, in order. The order of one repetition moves
    by one each repetition."""
    base, out = {"full": SET, "tiny": TINY_SET}[profile], []
    for rep in range(REPS[profile]):
        for case, clients, template in base[rep % len(base):] + base[:rep % len(base)]:
            out.append({"name": cell_name(case, clients, template, rep), "case": case, "clients": clients,
                        "template": template, "rep": rep, "profile": profile})
    return out


def chosen(cells, names):
    """The cells with the given names, in the set's order; None is all."""
    if names is None:
        return cells
    unknown = set(names) - {c["name"] for c in cells}
    if unknown or not names or len(set(names)) != len(names):
        raise SystemExit(f"no such cell, or a name given twice: {sorted(unknown) or names}")
    return [c for c in cells if c["name"] in names]


def requests_of(case, clients, count, profile):
    """(before the measured round, measured): the requests of one cell."""
    out = [READ_CLIENTS * READS[profile]] if case == "FT" else []
    for measured in ((True,) if case == "FT" else (False, True)):
        rows = clients if case == "A1" else count
        out.append(rows * wc.phase_rounds(case, clients, measured, profile))
    return tuple(out)


def tiny_requests():
    """Every workload request of the check stage after its seed. The seed is
    SEED_POSTS more, through Alerta, and the readiness probes are not counted."""
    cells = {cell_name(c, n, t, 0): sum(requests_of(c, n, TARGET_COUNT["tiny"], "tiny")) for c, n, t in TINY_SET}
    return {"growth compared (depth 3)": 2,
            "aging": TARGET_COUNT["tiny"] * wc.phase_rounds(*AGING, "tiny"), **cells}


def first_base(rows):
    """A createTime in ms that is later than every history entry of the rows."""
    times = [wc.micros(h["update_time"]) for r in rows for h in r["history"]]
    if not times or None in times:
        raise SuiteStop("a starting history without a readable time")
    return max(times) // 1000 + 1000


def make_target(row):
    """A target as write_checks wants it, from its own row."""
    return {f: row[f] for f in ("id", "resource", "event", "environment", "severity", "status", "service", "text",
                                "timeout", "value")} | {"user": "bench"}


def check_agreed(agreed, head, changed):
    """`changed`: what git reports as changed or new in the checkout."""
    if not head or agreed != head:
        raise SystemExit(f"this run is not the agreed one: --agreed {agreed!r}, the checked-out commit is {head!r}")
    if changed:
        raise SystemExit(f"the checkout is not the commit: {changed[:300]}")


def read_pilot(data, agreed):
    """The middle depth of a complete pilot of the same commit, or a refusal."""
    mid = data.get("mid") or {}
    if (data.get("stage") != "pilot" or data.get("problems") != [] or not isinstance(mid.get("depth"), int)
            or data.get("ok") is not True or data.get("stopped") or data.get("cleanup") != []):
        raise SystemExit("not the record of a complete pilot")
    if data.get("agreed") != agreed:
        raise SystemExit(f"the pilot is of {data.get('agreed')!r} and this run of {agreed!r}")
    fractions = {int(k): v for k, v in data["fractions"].items()}
    if [mid["depth"], mid["why"]] != list(wc.mid_depth(fractions)):
        raise SystemExit("the pilot's middle depth is not what its own fractions give")
    return mid["depth"]


# ------------------------------------------------------------ the counters

def reconcile(before, now, accepted):
    """The alerts table's update counter against what was accepted: "equal",
    "short" (not yet complete), or why it can never be trusted. Two equal
    readings can both be stale, so equality with the plan is the only end."""
    if now["db_reset"] != before["db_reset"]:
        return "the statistics were reset"
    for f in ("upd", "ins", "del", "hot"):
        if now[f] < before[f]:
            return f"the counter {f} fell"
    if now["ins"] != before["ins"] or now["del"] != before["del"]:
        return "another writer: rows were inserted or deleted"
    delta, want = now["upd"] - before["upd"], UPDATES_PER_WRITE * accepted
    if delta > want:
        return f"another writer: {delta} row updates, {want} expected"
    return "equal" if delta == want else "short"


def settle(ops, before, accepted):
    """Wait until the counters hold every accepted write. Returns (sample,
    problems). The wait starts at the phase's end; nothing is killed, so the
    pool stays warm. 11 s is when an idle backend is expected to have
    flushed, not an upper bound: what decides is the count."""
    start = ops.monotonic()
    ops.sleep(SETTLE_S)
    while True:
        sample = ops.counters()
        told = reconcile(before, sample, accepted)
        if told == "equal":
            return sample, []
        if told != "short":
            return sample, [told]
        if ops.monotonic() - start >= SETTLE_LIMIT_S:
            return sample, [f"the counters hold {sample['upd'] - before['upd']} row updates of "
                            f"{UPDATES_PER_WRITE * accepted} after {SETTLE_LIMIT_S} s"]
        ops.sleep(0.5)


MAINTENANCE = ("autovacuum", "autoanalyze", "toast_autovacuum")


def maintenance_of(before, after):
    """Observed maintenance between two counter readings, with the raw
    values, and apart from it an estimate: were there more changes at the
    second reading than the threshold? The second says only that a launcher
    that came then could have started it."""
    return {"observed": [f for f in MAINTENANCE if before[f] != after[f]]
            + (["maintenance running"] if before["maintenance_running"] or after["maintenance_running"] else []),
            "estimated_eligible": [n for n, changed, above in (
                ("autovacuum", "dead_estimate", "vacuum_above"),
                ("autoanalyze", "mod_since_analyze", "analyze_above")) if after[changed] > after[above]],
            "raw": [{f: c[f] for f in (*MAINTENANCE, "maintenance_running", "mod_since_analyze", "analyze_above",
                                       "dead_estimate", "vacuum_above")} for c in (before, after)]}


def flags_of(observed, marks):
    """What is printed beside a cell's numbers: a checkpoint between the two
    boundaries, and the maintenance of `alerts` or its TOAST table that was
    observed between the two counter readings (a wider interval)."""
    out = []
    if marks and (marks[0]["redo_lsn"], marks[0]["checkpoints"]) != (marks[1]["redo_lsn"], marks[1]["checkpoints"]):
        out.append("checkpoint")
    return out + observed


def block_problems(before, after):
    """FT: the reads before the measured round must leave every target's page
    as it was. Each map has a block's line pointers in use and free bytes."""
    if not before or set(before) != set(after):
        return ["the targets are not on the same pages after the reads"]
    return [f"the reads changed the page {b} of a target: {before[b]} -> {after[b]}"
            for b in sorted(before) if before[b] != after[b]]


def page_summary(pages, previous):
    """The targets' pages at one point: free bytes (from the free space map:
    an estimate), moves since the point before, relpages."""
    free = sorted(p["free"] for p in pages["targets"])
    q = statistics.quantiles(free, n=4) if len(free) > 1 else [free[0]] * 3
    out = {"free_estimate": {"min": free[0], "q1": q[0], "median": q[1], "q3": q[2], "max": free[-1]},
           "relpages": pages["relpages"], **wc.start_blocks([p["ctid"] for p in pages["targets"]])}
    blocks = [p["block"] for p in pages["targets"]]
    out["fullest_block_targets"] = max(blocks.count(b) for b in set(blocks))
    out["targets_sharing_a_block"] = sum(1 for b in blocks if blocks.count(b) > 1)
    if previous is not None:
        old = {p["id"]: p for p in previous["targets"]}
        out["ctid_changed"] = sum(1 for p in pages["targets"] if old[p["id"]]["ctid"] != p["ctid"])
        out["block_changed"] = sum(1 for p in pages["targets"] if old[p["id"]]["block"] != p["block"])
    return out


def percentile(values, p):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(p * len(ordered)))]


def timing(results):
    """The measured round as the writers saw it. Requests of all writers are
    on the shared start's clock."""
    times = [(r[3], r[4]) for res in results for r in res["requests"]]
    seconds = (max(t1 for _, t1 in times) - min(t0 for t0, _ in times)) / 1e6
    took = [t1 - t0 for t0, t1 in times]
    return {"requests": len(times), "round_s": seconds, "per_s": len(times) / seconds if seconds else None,
            "p50_ms": percentile(took, 0.50) / 1000, "p99_ms": percentile(took, 0.99) / 1000,
            "last_end_us": max(t1 for _, t1 in times),
            "writer_spread_ms": [[percentile([r[4] - r[3] for r in res["requests"]], 0.50) / 1000,
                                  percentile([r[4] - r[3] for r in res["requests"]], 0.99) / 1000]
                                 for res in sorted(results, key=lambda r: r["number"])]}


def figures(cell):
    """What a scored cell reports per write. A figure is absent when its
    interval is not established. Row updates and HOT updates are of `alerts`
    alone and need both reconciliations. WAL is the cluster's, by insert
    position at the two boundaries. Full-page images are counted in the WAL
    between the same positions, in this database."""
    n, out = cell["measured"]["accepted"], {}
    m0, m1 = cell.get("boundaries") or (None, None)
    if m0 and m1 and m0["done_before_start"]:
        out["server_cpu_ms_per_write"] = 1000 * (m1["server_cpu_s"] - m0["server_cpu_s"]) / n
        out["postgres_cpu_ms_per_write"] = 1000 * (m1["postgres_cpu_s"] - m0["postgres_cpu_s"]) / n
        out["cluster_wal_insert_bytes_per_write"] = (m1["mark"]["lsn_bytes"] - m0["mark"]["lsn_bytes"]) / n
        fpi = cell.get("fpi")
        if fpi and fpi.get("complete") is True:
            out["fpi_per_write"] = fpi["images"] / n
            out["fpi_bytes_per_write"] = fpi["bytes"] / n
    settled = cell.get("settled") or {}
    if settled.get("before_problems") == [] and settled.get("measured_problems") == []:
        a, b = settled["before"], settled["measured"]
        out["alerts_row_updates_per_write"] = (b["upd"] - a["upd"]) / n
        out["alerts_hot_share"] = (b["hot"] - a["hot"]) / (b["upd"] - a["upd"])
    return out


def score(cell):
    """(scored, why not). There is no profile argument: only the full table's
    plan, the full request totals and the constant population are ever
    scored, whatever the caller says it ran."""
    why = list(cell["problems"])
    key = (cell["case"], cell["clients"])
    want = FULL_REQUESTS.get(key)
    if want is None:
        return False, [*why, f"no such cell: {key}"]
    first = "reads" if cell["case"] == "FT" else cell["case"]
    for part, phase, n, count in (("before", first, want[0], cell.get("before")),
                                  ("measured", cell["case"], want[1], cell.get("measured"))):
        if not count:
            why.append(f"the {part} phase is missing")
            continue
        if count["profiles"] != ["full"] or count["case"] != phase:
            why.append(f"the {part} phase is not the full table's: {count['case']} {count['profiles']}")
        if count["planned"] != n or count["accepted"] != n:
            why.append(f"{part}: {count['planned']} planned, {count['accepted']} accepted, {n} wanted")
    distinct = 1 if cell["case"] == "A1" else wc.TARGETS
    if cell.get("population") != distinct:
        why.append(f"{cell.get('population')} distinct alerts, {distinct} wanted")
    if cell.get("alerts") != ROWS["full"]:
        why.append(f"{cell.get('alerts')} alerts in the copy, {ROWS['full']} wanted")
    settled = cell.get("settled") or {}
    for part in ("before", "measured"):
        if settled.get(f"{part}_problems") != []:
            why.append(f"the counters of the {part} phase are not reconciled")
    m0 = (cell.get("boundaries") or [None])[0]
    if not m0 or not m0["done_before_start"]:
        why.append("the first boundary was not complete before the start")
    if cell.get("teardown") != []:
        why.append(f"the teardown has problems: {cell.get('teardown')}")
    return not why, why


# ------------------------------------------------- growth against real requests

def synthetic_problems(template, real, synthetic, real_writes, sql_writes, target):
    """The row that SQL grew against the row that real requests grew, from
    the same template. `real_writes`: per request {receive_id, value,
    create_ms, start_ms, end_ms, last_receive_ms, parsed, body_ids};
    `sql_writes`: per statement {receive_id, value, create_ms, before_us,
    after_us}."""
    out = []
    columns = {*NOT_WRITTEN, *WRITTEN_EQUAL, *APART}
    for name, row in (("template", template), ("real", real), ("synthetic", synthetic)):
        if set(row) != columns:
            out.append(f"{name}: columns in no class or absent: {sorted(set(row) ^ columns)}")
    if out:
        return out
    n = len(real_writes)
    if len(sql_writes) != n or not n:
        return [f"{n} real requests, {len(sql_writes)} statements"]
    for k, (a, b) in enumerate(zip(real_writes, sql_writes)):
        if (a["value"], a["create_ms"]) != (b["value"], b["create_ms"]):
            out.append(f"write {k}: the value or createTime differs")
        if a["parsed"] != a["body_ids"] or None in a["parsed"] or a["parsed"][0] != template["id"]:
            out.append(f"request {k}: the ids of the tail {a['parsed']} are not the body's {a['body_ids']}")
        elif a["parsed"][1] != a["receive_id"]:
            out.append(f"request {k}: its receive id is not the answer's")
    for f in NOT_WRITTEN:
        if not real[f] == synthetic[f] == template[f]:
            out.append(f"{f}: a duplicate does not write it, and it changed")
    for f in WRITTEN_EQUAL:
        if real[f] != synthetic[f]:
            out.append(f"{f}: {real[f]!r} real, {synthetic[f]!r} synthetic")
    last = real_writes[-1]
    for f, want in (("value", last["value"]), ("status", template["status"]), ("repeat", True), ("raw_data", None),
                    ("duplicate_count", template["duplicate_count"] + n), ("text", template["text"]),
                    ("service", template["service"]), ("timeout", template["timeout"])):
        if real[f] != want:
            out.append(f"{f}: {real[f]!r}, {want!r} expected")
    for name, row in (("real", real), ("synthetic", synthetic)):
        if sorted(row["tags"]) != sorted(set(template["tags"])):
            out.append(f"{name}: the tags are not the template's, each once")
    if real["last_receive_id"] != last["receive_id"] or synthetic["last_receive_id"] != sql_writes[-1]["receive_id"]:
        out.append("last_receive_id is not the newest write's")
    for name, row, writes in (("real", real, real_writes), ("synthetic", synthetic, sql_writes)):
        ids = [w["receive_id"] for w in writes]
        want = wc.expected_history(target, template["history"], writes)
        out += wc.history_problems(name, [wc.entry(h) for h in row["history"]], want, False)
        old = {h["id"] for h in template["history"]} | {template["last_receive_id"], template["id"]}
        if len(set(ids)) != n or None in ids or old & set(ids):
            out.append(f"{name}: generated ids are not fresh and distinct")
    if {w["receive_id"] for w in real_writes} & {w["receive_id"] for w in sql_writes}:
        out.append("a generated id is in both rows")
    previous = None
    for k, w in enumerate(real_writes):
        if not w["start_ms"] <= w["last_receive_ms"] <= w["end_ms"]:
            out.append(f"request {k}: last_receive_time is outside the request")
        if previous is not None and w["last_receive_ms"] < previous:
            out.append(f"request {k}: last_receive_time fell")
        previous = w["last_receive_ms"]
    got, window = wc.micros(synthetic["last_receive_time"]), sql_writes[-1]
    if got is None or not window["before_us"] // 1000 * 1000 <= got <= window["after_us"]:
        out.append("the synthetic last_receive_time is outside its statement")
    if wc.micros(real["last_receive_time"]) != last["last_receive_ms"] * 1000:
        out.append("the real last_receive_time is not the one read after the last request")
    return out


@contextlib.contextmanager
def scratch(ops, name, template):
    """A scratch copy, dropped in the same way as a cell's, on every path."""
    error = None
    try:
        ops.make_copy(name, template)
        yield
    except BaseException as e:
        error = e
    told, overrun = teardown(ops, name)
    if told and not isinstance(error, Overrun) and overrun is None:
        raise SuiteStop(f"the scratch copy {name} is not gone: {told}" + (f"; after {error!r}" if error else ""))
    if error or overrun:
        raise error or overrun


def external(ops, targets, name, depth):
    """(fraction, size) at a depth that every one of the targets has."""
    return wc.external_reading(ops.external(targets, name), len(targets), depth)


def compare_growth(ops, template, depth, also_size=None):
    """Grow the first target on two copies, one by SQL and one by real
    requests, and compare. Returns {"problems", "depth", "fractions",
    "sizes"}; the fraction is of all the template's targets at each depth.
    `also_size`: one depth more, for its size alone."""
    out = {"depth": depth, "fractions": {}, "sizes": {}, "problems": []}
    targets, base = template["targets"], template["base_ms"]
    first = targets[0]
    with scratch(ops, "sql", template):
        before = ops.full_row("sql", first["id"])
        out["fractions"][1], out["sizes"][1] = external(ops, targets, "sql", 1)
        sql_writes = []
        for k in range(depth - 1):
            sql_writes.append(ops.grow("sql", targets, k, base + k))
            out["fractions"][k + 2], out["sizes"][k + 2] = external(ops, targets, "sql", k + 2)
            if (k + 1) % 10 == 0:
                ops.plain_vacuum("sql")
        synthetic = ops.full_row("sql", first["id"])
        if also_size is not None:
            for k in range(depth - 1, also_size - 1):
                ops.grow("sql", targets, k, base + k)
            out["sizes"][also_size] = external(ops, targets, "sql", also_size)[1]
    with scratch(ops, "real", template):
        if ops.full_row("real", first["id"]) != before:
            out["problems"].append("the two scratch copies do not start equal")
        ops.start_server("real", "growth")
        real_writes = [ops.one_write("real", first, wc.grown_value(0, k), base + k) for k in range(depth - 1)]
        real = ops.full_row("real", first["id"])
    out["problems"] += synthetic_problems(before, real, synthetic, real_writes, sql_writes, first)
    return out


# ------------------------------------------------------------------ the cell

def run_phase(ops, case, clients, measured, targets, base_ms, profile, previous, tag, boundaries=False):
    """One phase: plan, writers, the checks of the answers. Returns a dict;
    `sent` is None when a check failed, so that nothing is joined from it."""
    start_at = ops.time() + LEAD_S
    plans = wc.phase_plan(case, clients, measured, targets, base_ms, start_at, profile)
    results, marks = ops.run_writers(plans, tag, boundaries)
    problems = wc.phase_problems(plans, results, len(targets), previous)
    sent = wc.accepted(plans, results) if not problems else None
    return {"case": case, "clients": clients, "measured": measured, "profiles": sorted({p["profile"] for p in plans}),
            "planned": sum(p["planned"] for p in plans),
            "accepted": sum(1 for r in results for q in r["requests"] if q[2] == 201),
            "problems": [f"{tag}: {m}" for m in problems], "sent": sent, "plans": plans, "results": results,
            "marks": marks}


def facts(phase):
    """The part of a phase that is kept in the record."""
    return {k: phase[k] for k in ("case", "clients", "measured", "profiles", "planned", "accepted")}


def observe(ops, template, ids, counted):
    """The observers' reading of the copy: every target of the template, the
    same rows in the same order in every cell (A1 too, which writes one of
    them), and never between the two boundaries. `rows`, `pages` and `chunks`
    are then of the cell's own `ids`."""
    every = [t["id"] for t in template["targets"]]
    rows, pages = ops.rows("cell", every), ops.pages("cell", every)
    chunks = ops.chunks("cell", every)
    out = {"rows": rows, "pages": pages, "chunks": chunks, "others": []}
    if len(ids) < len(every):
        out["rows"] = rows[:len(ids)]
        out["others"] = rows[len(ids):]
        out["pages"] = dict(pages, targets=[p for p in pages["targets"] if p["id"] in ids])
        out["chunks"] = {i: chunks[i] for i in ids}
    if counted:
        out["sizes"] = ops.sizes("cell")
    return out


def cell_body(ops, spec, template, cell):
    case, clients, profile = spec["case"], spec["clients"], spec["profile"]
    counted = profile == "full"
    targets = template["targets"][:1] if case == "A1" else template["targets"]
    ids = [t["id"] for t in targets]
    problems = cell["problems"]
    ledger = copy.deepcopy(template["ledger"])
    seen = {t: set(ledger.get(target["id"], ())) for t, target in enumerate(targets)}
    # Every row that this cell does not write, targets too (A1 writes one).
    other = ops.untouched("cell", ids)
    cell["alerts"] = other["alerts"]
    ops.checkpoint()
    ops.start_server("cell", spec["name"])
    start = observe(ops, template, ids, counted)
    problems += wc.population_problems(case, ids, start["rows"], profile)
    problems += wc.depth_problems(start["rows"] + start["others"], template["depth"])
    cell["population"] = len({r.get("id") for r in start["rows"]} - {None})
    counters = ops.counters() if counted else None
    if problems:
        return
    # The phase before the measured one: the warm-up, or FT's reads, which
    # write nothing to `alerts`.
    if case == "FT":
        blocks, previous, base = ops.blocks("cell", ids), None, template["base_ms"]
        planned = READ_CLIENTS * READS[profile]
        answered = ops.warm_reads(READ_CLIENTS, READS[profile])
        cell["before"] = {"case": "reads", "profiles": [profile], "planned": planned,
                          "accepted": sum(1 for status in answered if status == 200)}
        if answered != [200] * planned:
            problems.append(f"the reads before the round: {cell['before']['accepted']} of {planned} answered 200")
        writes = 0
    else:
        phase = run_phase(ops, case, clients, False, targets, template["base_ms"], profile, None,
                          f"{spec['name']}-warm")
        cell["before"], writes = facts(phase), phase["accepted"]
        previous, base = phase["plans"], wc.next_base(phase["plans"])
        problems += phase["problems"]
    if problems:
        return
    if counted:
        sample, told = settle(ops, counters, writes)
        cell["settled"] = {"start": counters, "before": sample, "before_problems": told}
        cell["maintenance"] = {"before": maintenance_of(counters, sample)}
        problems += [f"before: {m}" for m in told]
        counters = sample
    ready = observe(ops, template, ids, counted)
    if case == "FT":
        after = ops.blocks("cell", ids)
        ops.keep(f"blocks-{spec['name']}.json", {"before": blocks, "after": after})
        problems += block_problems(blocks, after)
        if (ready["rows"], ready["pages"]["targets"]) != (start["rows"], start["pages"]["targets"]):
            problems.append("the reads changed a target")
    else:
        problems += wc.rows_problems(case, targets, start["rows"], ready["rows"], phase["sent"], seen)
    cell["pages"] = {"cell start": page_summary(start["pages"], template["pages"]),
                     "measured start": page_summary(ready["pages"], start["pages"])}
    if problems:
        return
    if case == "FT":
        ops.checkpoint()
    measured = run_phase(ops, case, clients, True, targets, base, profile, previous,
                         f"{spec['name']}-measured", boundaries=counted)
    cell["measured"], cell["boundaries"] = facts(measured), measured["marks"]
    problems += measured["problems"]
    if problems:
        return
    cell["timing"] = timing(measured["results"])
    if counted:
        sample, told = settle(ops, counters, measured["accepted"])
        cell["settled"].update({"measured": sample, "measured_problems": told})
        problems += [f"measured: {m}" for m in told]
        m0, m1 = measured["marks"]
        cell["maintenance"]["measured"] = maintenance_of(counters, sample)
        cell["flags"] = flags_of(cell["maintenance"]["measured"]["observed"], (m0["mark"], m1["mark"]))
        cell["fpi"] = write_db.read_fpi(ops.flushed, ops.scan, m0["mark"]["lsn"], m1["mark"]["lsn"])
        cell["uncertified"] = ops.uncertified()
    end = observe(ops, template, ids, counted)
    problems += wc.population_problems(case, ids, end["rows"], profile)
    problems += wc.rows_problems(case, targets, ready["rows"], end["rows"], measured["sent"], seen)
    cell["pages"]["cell end"] = page_summary(end["pages"], ready["pages"])
    cell["retention"] = wc.retention(ready["chunks"], end["chunks"])
    if counted:
        cell["sizes"] = {"before": ready["sizes"], "after": end["sizes"]}
    problems += wc.untouched_problems(other, ops.untouched("cell", ids))
    if not start["others"] == ready["others"] == end["others"]:
        problems.append("a target that A1 does not write changed")


def teardown(ops, db):
    """Every step, whatever the one before did: writers, server, the pool
    hold of this database alone, no backend (seen from the maintenance
    database), the drop, and the proof that it is gone. The hold stays.
    An Overrun in a step is kept until the last step is done."""
    problems, overrun = [], None
    for step in (ops.kill_writers, ops.stop_server, lambda: ops.hold(db), lambda: ops.wait_empty(db),
                 lambda: ops.drop(db), lambda: ops.gone(db)):
        try:
            told = step()
        except Overrun as e:
            overrun, told = e, f"over the limit: {e}"
        except Exception as e:
            told = repr(e)
        if told:
            problems.append(told)
    return problems, overrun


def run_cell(ops, spec, template):
    """One cell, from its copy to the proof that the copy is gone."""
    cell = {**spec, "problems": [], "flags": []}
    overrun = None
    try:
        ops.make_copy("cell", template)
        cell_body(ops, spec, template, cell)
    except Overrun as e:
        overrun = e
        cell["problems"].append(f"stopped: {e}")
    except Exception as e:
        cell["problems"].append(f"stopped: {e!r}")
    try:
        cell["disk"] = ops.disk(spec["name"])
    except Overrun as e:
        overrun = overrun or e
        cell["problems"].append(f"stopped: {e}")
    except Exception as e:
        cell["problems"].append(f"disk: {e!r}")
    cell["teardown"], late = teardown(ops, "cell")
    cell["scored"], cell["unscored_because"] = score(cell)
    if cell["scored"]:
        cell["figures"] = figures(cell)
    return cell, overrun or late


def run_cells(ops, specs, templates, save):
    """Every cell of the list, one after the other. Stops when a copy is not
    shown to be gone: no second writable copy may exist."""
    out = []
    for spec in specs:
        cell, overrun = run_cell(ops, spec, templates[spec["template"]])
        out.append(cell)
        save(out)
        if overrun:
            raise overrun
        if cell["teardown"]:
            raise SuiteStop(f"{spec['name']}: {cell['teardown']}")
    return out


# ------------------------------------------------------------- the templates

def build_fresh(ops, profile):
    """The frozen template "fresh": the copy of the pgtune template with the
    arm's index and the extensions."""
    ops.make_base("fresh")
    ids = ops.choose_targets("fresh", TARGET_COUNT[profile])
    return freeze(ops, "fresh", ids, {}, profile, None, 1)


def freeze(ops, name, ids, ledger, profile, pages_before, depth):
    """Record a template, its target list included, and close it to every
    session. It gets the name of a depth only when every target has it."""
    rows = ops.target_rows(name, ids)
    problems = wc.population_problems("B", ids, rows, profile)
    problems += wc.depth_problems(rows, depth)
    for r in rows:
        problems += wc.seed_problems(r)
    if problems:
        raise SuiteStop(f"template {name}: {problems[:5]}")
    pages = ops.pages(name, ids)
    ctids = {p["id"]: p["ctid"] for p in pages["targets"]}
    ops.keep(f"targets-{name}.json", [{**{f: r[f] for f in ("id", "severity", "event", "status")},
                                       "ctid": ctids[r["id"]]} for r in rows])
    told = ops.freeze(name)
    if told:
        raise SuiteStop(f"template {name} is not closed: {told}")
    return {"name": name, "targets": [make_target(r) for r in rows], "ledger": ledger,
            "depth": depth, "base_ms": first_base(rows), "pages": pages,
            # Another seed has other random ids: two stages with different digests are independent samples.
            "targets_sha256": hashlib.sha256("\n".join(ids).encode()).hexdigest(),
            "page_record": page_summary(pages, pages_before)}


def build_aged(ops, name, fresh, depth, profile):
    """An aged template: a copy of "fresh", grown to the depth, then two
    whole rounds of fixed-value duplicates through Alerta, then VACUUM
    (ANALYZE). The receive ids of those rounds are its ledger, by the
    alert's own id."""
    ids = [t["id"] for t in fresh["targets"]]
    try:
        ops.make_copy(name, fresh)
        for k in range(depth - 1):
            ops.grow(name, fresh["targets"], k, fresh["base_ms"] + k)
            if (k + 1) % 10 == 0:
                ops.plain_vacuum(name)
        rows = ops.target_rows(name, ids)
        targets, base = [make_target(r) for r in rows], first_base(rows)
        ops.start_server(name, f"aging-{name}")
        counted = profile == "full"
        counters = ops.counters(name) if counted else None
        phase = run_phase(ops, *AGING, targets, max(base, fresh["base_ms"]), profile, None, f"aging-{name}")
        problems, seen = list(phase["problems"]), {}
        if not problems:
            if counted:
                _, told = settle_named(ops, name, counters, phase["accepted"])
                problems += told
            problems += wc.rows_problems("B", targets, rows, ops.target_rows(name, ids), phase["sent"], seen)
        if problems:
            raise SuiteStop(f"template {name}: the aging failed: {problems[:5]}")
        told = [m for m in (ops.kill_writers(), ops.stop_server()) if m]
        if told:
            raise SuiteStop(f"template {name}: {told}")
        ops.vacuum(name)
        ledger = {target["id"]: sorted(seen[t]) for t, target in enumerate(targets)}
        out = freeze(ops, name, ids, ledger, profile, fresh["pages"], depth)
    except BaseException as e:
        # An aged template that is not whole must not stay, the Overrun included.
        told, _ = teardown(ops, name)
        if told:
            raise SuiteStop(f"template {name}: {e!r}; its teardown: {told}") from e
        raise
    out["base_ms"] = max(out["base_ms"], wc.next_base(phase["plans"]), fresh["base_ms"])
    return out


def settle_named(ops, name, before, accepted):
    """settle() on a template instead of the cell's copy."""
    class Named:
        sleep, monotonic = staticmethod(ops.sleep), staticmethod(ops.monotonic)

        @staticmethod
        def counters():
            return ops.counters(name)
    return settle(Named, before, accepted)


# ---------------------------------------------------------------- the stages

def stage_check(ops, record, save):
    record["requests"], record["seed_requests"] = tiny_requests(), SEED_POSTS
    fresh = build_fresh(ops, "tiny")
    record["targets_sha256"] = fresh["targets_sha256"]
    record["growth"] = compare_growth(ops, fresh, 3)
    aged = build_aged(ops, "aged1", fresh, 1, "tiny")

    def keep(cells):
        record["cells"] = cells
        save(record)
    run_cells(ops, cell_set("tiny"), {"fresh": fresh, "aged1": aged}, keep)
    record["ok"] = (record["growth"]["problems"] == []
                    and all(c["problems"] == [] and c["teardown"] == [] for c in record["cells"])
                    and not any(c["scored"] for c in record["cells"]))


def stage_pilot(ops, record, save):
    fresh = build_fresh(ops, "full")
    record["pages"], record["targets_sha256"] = fresh["page_record"], fresh["targets_sha256"]
    growth = compare_growth(ops, fresh, wc.MID_LAST, wc.LIMIT)
    record.update({"fractions": growth["fractions"], "sizes": growth["sizes"], "problems": growth["problems"],
                   "disk": ops.disk("pilot")})
    if not record["problems"]:
        depth, why = wc.mid_depth(growth["fractions"])
        record["mid"] = {"depth": depth, "why": why}
    record["ok"] = record["problems"] == []


def external_frozen(ops, template):
    """The external fraction and the size of a frozen template, on a copy of it."""
    with scratch(ops, "sql", template):
        return external(ops, template["targets"], "sql", template["depth"])


def stage_cells(ops, record, save, mid, names):
    specs = chosen(cell_set("full"), names)
    needed = {s["template"] for s in specs}
    templates = {"fresh": build_fresh(ops, "full")}
    for name, depth in (("aged1", 1), ("agedm", mid), ("aged100", 100)):
        if name in needed:
            templates[name] = build_aged(ops, name, templates["fresh"], depth, "full")
    record["mid_depth"] = mid
    record["templates"] = {n: {"pages": t["page_record"], "depth": t["depth"], "base_ms": t["base_ms"],
                               "targets_sha256": t["targets_sha256"],
                               "external_fraction_and_size": external_frozen(ops, t)} for n, t in templates.items()}
    record["planned_cells"] = [s["name"] for s in specs]

    def keep(cells):
        record["cells"] = cells
        save(record)
    run_cells(ops, specs, templates, keep)
    record["ok"] = [c["name"] for c in record["cells"] if c["scored"]] == record["planned_cells"]


def run_stage(live, out, profile, record, work, limits):
    """The stage under its limit, then the cleanup under its own. Whatever
    happens, the cleanup runs, and after it every process that is left is
    killed. Returns the exit status; `record` says why."""
    ops = None
    try:
        with Deadline(*limits, live.kill_and_exit) as limit:
            try:
                try:
                    ops = live.LiveOps(out, profile, ROWS[profile])
                    record["env"] = ops.environment()
                    work(ops)
                except (Exception, Overrun, SystemExit) as e:
                    record["stopped"], record["ok"] = repr(e), False
                limit.cleanup()
            except Overrun as e:  # between the two lines above
                record["stopped"], record["ok"] = repr(e), False
                limit.cleanup()
            # From here on nothing is raised by the limit.
            record["cleanup"] = ops.close() if ops else []
            record["disk_peaks"] = ops.disk_peaks() if ops else None
    except Exception as e:
        record["stopped"], record["ok"] = f"the cleanup: {e!r}", False
    finally:
        left = live.kill_children()
    record.setdefault("cleanup", ["the cleanup did not end"])
    record["cleanup"] += left
    if record["cleanup"] or ops is None:
        record["ok"] = False
    return 0 if record["ok"] else 1


def spread(values):
    return f"{min(values):.3f} / {statistics.median(values):.3f} / {max(values):.3f}" if values else "-"


FIGURES = ("server_cpu_ms_per_write", "postgres_cpu_ms_per_write", "cluster_wal_insert_bytes_per_write",
           "alerts_row_updates_per_write", "alerts_hot_share", "fpi_per_write")
TIMES = ("per_s", "p50_ms", "p99_ms")


def covered(good, figure):
    """A figure's spread over the scored repetitions that have it. Page
    images always say how many those are; another figure when one lacks it."""
    have = [c for c in good if figure in c["figures"]]
    lack = [f"r{c['rep']}" for c in good if figure not in c["figures"]]
    out = spread([c["figures"][figure] for c in have])
    if lack or (figure == "fpi_per_write" and good):
        out += f" ({len(have)} of {len(good)}" + (f"; withheld: {', '.join(lack)}" if lack else "") + ")"
    return out


def one(value):
    return "withheld" if value is None else f"{value:.3f}"


def summary(record):
    """The tables. Every repetition's values are in results.json; in the
    first table each figure is minimum / median / maximum of the scored
    repetitions, with the flags beside it, and a cell that is not scored
    gives no figure. A group with observed maintenance or a checkpoint in one
    repetition is shown again with every repetition on its own line."""
    tiny = record["stage"] == "check"
    lines = [f"# Write case W1, stage {record['stage']}", ""]
    if tiny:
        lines += ["**Plumbing, not a result.** 16 targets of 1,000 alerts, no counters; nothing here is scored.", ""]
    lines += ["WAL bytes are the cluster's, by insert position. Row updates and HOT updates are of `alerts` alone. "
              "Full-page images are of this database, counted in the WAL: the scored repetitions that have the figure, "
              "of all scored ones. Dead rows are an estimate and have no figure. FT is the first write per target "
              "after read preparation.", "",
              "| case | c | template | scored | requests/s | p50 ms | p99 ms | server CPU ms | PostgreSQL CPU ms "
              "| WAL bytes | row updates | HOT share | page images | flags |",
              "|---|---:|---|---:|---|---|---|---|---|---|---|---|---|---|"]
    groups = {}
    for c in record.get("cells", []):
        groups.setdefault((c["case"], c["clients"], c["template"]), []).append(c)
    each = []
    for (case, clients, template), cells in groups.items():
        good = [c for c in cells if c["scored"]]
        row = [spread([c["timing"][k] for c in good]) for k in TIMES] + [covered(good, f) for f in FIGURES]
        flags = "; ".join(f"r{c['rep']}: {', '.join(c['flags'])}" for c in cells if c["flags"]) or "-"
        lines.append(f"| {case} | {clients} | {template} | {len(good)}/{len(cells)} | " + " | ".join(row)
                     + f" | {flags} |")
        told = [c.get("maintenance") or {} for c in good]
        if any(c["flags"] for c in good) or any(m["before"]["observed"] for m in told):
            for c, m in zip(good, told):
                each.append(f"| {case} | {clients} | {template} | r{c['rep']} | "
                            + " | ".join([one(c["timing"][k]) for k in TIMES]
                                         + [one(c["figures"].get(f)) for f in FIGURES])
                            + f" | {', '.join(c['flags']) or '-'} | {', '.join(m['before']['observed']) or '-'} "
                            + f"| {', '.join(m['measured']['estimated_eligible']) or '-'} |")
    if each:
        lines += ["", "Each repetition of every group in which one has a flag, or had maintenance in the phase before "
                  "the measured one. *Observed* is what the counters show; *eligible* is an estimate from the changes "
                  "counted at the last reading and the threshold, and says nothing about what ran. A repetition "
                  "without a flag is not shown to be free of maintenance.", "",
                  "| case | c | template | rep | requests/s | p50 ms | p99 ms | server CPU ms | PostgreSQL CPU ms "
                  "| WAL bytes | row updates | HOT share | page images | observed, measured | observed, before "
                  "| eligible |",
                  "|---|---:|---|---|---|---|---|---|---|---|---|---|---|---|---|---|", *each, ""]
    for c in record.get("cells", []):
        if tiny and (c["problems"] or c["teardown"]):
            lines.append(f"- FAILED {c['name']}: {(c['problems'] + c['teardown'])[:3]}")
        if not tiny and not c["scored"]:
            lines.append(f"- NOT SCORED {c['name']}: {c['unscored_because'][:3]}")
        if c["scored"] and (c.get("fpi") or {}).get("complete") is not True:
            lines.append(f"- PAGE IMAGES WITHHELD {c['name']}: {(c.get('fpi') or {}).get('withheld')}")
    if record.get("stopped"):
        lines += ["", f"STOPPED: {record['stopped']}"]
    return lines


# ---------------------------------------------------------------- self-test

class FakeOps(write_db.Databases):
    """A model of write_ops.LiveOps: rows in memory, Alerta's duplicate as
    write_checks' self-test models it, a counter that is late by some
    readings. A reading gives the columns that the live query gives and no
    other (wc.ROW_FIELDS), and the life of a database is write_db's, as in
    LiveOps. `fail` = (operation, n): its n-th call raises."""

    TRIES = 3

    def __init__(self, profile="tiny", fail=None, late=0, error=RuntimeError):
        super().__init__()
        self.profile, self.fail, self.late, self.error = profile, fail, late, error
        self.calls, self.dbs, self.server, self.frozen = [], {}, None, set()
        self.oids, self.unfinished, self.swept = {}, {}, None
        self.clock, self.n, self.upd, self.spoil, self.pending, self.stuck = 1000.0, 0, 0, {}, 0, False
        self.kept = {}

    def op(self, name, *args):
        self.calls.append((name, *args))
        self.n += 1
        if self.fail and self.fail[0] == name and [c[0] for c in self.calls].count(name) == self.fail[1]:
            if self.error is Overrun:
                raise Overrun("test")
            raise self.error(f"{name} failed")

    def time(self):
        return self.clock

    monotonic = time

    def sleep(self, s):
        self.op("sleep", s)
        self.clock += s

    @staticmethod
    def duplicate(row, w, target):
        """model_duplicate() without a copy of the older entries."""
        new = wc.model_duplicate(dict(row, history=row["history"][:1]), w, target)
        new["history"] = (new["history"] + row["history"][1:])[:wc.LIMIT]
        return new

    @staticmethod
    def project(row, fields):
        """The columns of the live query; row_md5 is of everything in the row."""
        out = {f: copy.deepcopy(row.get(f)) for f in fields}
        out["row_md5"] = hashlib.md5(json.dumps(row, sort_keys=True).encode()).hexdigest() if row else None
        return out

    # databases: write_db's steps
    def db(self, name):
        return name

    def find(self, name):
        return self.oids.get(name)

    def issue_create(self, name, source, oid):
        self.op("issue_create", name)
        if self.spoil.get("create", (None,))[0] == name:
            self.unfinished[oid] = (name, source)
            raise Overrun("the psql of a CREATE was killed")
        self.born(name, source, oid)

    def born(self, name, source, oid):
        self.oids[name], self.dbs[name] = oid, copy.deepcopy(self.dbs.get(source, {}))

    def creating(self, name, oid, end):
        if oid not in self.unfinished:
            return False
        if end:
            return True
        made = self.unfinished.pop(oid)
        if self.spoil["create"][1] == "commits":
            self.born(*made, oid)
        return False

    def empty(self, db):
        return True

    def kill_pool(self, name):
        return None

    def resume_pool(self, name):
        self.op("resume", name)

    def drop_now(self, name):
        if not self.stuck:
            del self.oids[name], self.dbs[name]

    def pause(self):
        pass

    # templates
    def make_base(self, name):
        self.op("make_base", name)
        self.create(name, "seed")
        n = TARGET_COUNT[self.profile]
        self.dbs[name] = {}
        for i in range(n + 3):
            row = wc.model_alert(i, 1, 1_764_000_000_000)
            row.update(resource=f"r{i}", environment="P", service=["w"], text="t", timeout=86400,
                       attributes={"ip": "i"})
            self.dbs[name][row["id"]] = row
        # The newest history of all is a target's, and not the first one's.
        self.dbs[name]["a7"]["history"] = wc.model_alert(7, 1, 1_764_000_090_000)["history"]

    def choose_targets(self, name, count):
        self.op("choose_targets", name, count)
        return [f"a{i}" for i in range(count)]

    def vacuum(self, name):
        self.op("vacuum", name)

    plain_vacuum = vacuum

    def freeze(self, name):
        self.op("freeze", name)
        self.frozen.add(name)
        return self.spoil.get("freeze")

    def target_rows(self, name, ids):
        self.op("target_rows", name)
        return [self.project(self.dbs[name][i], wc.TARGET_FIELDS) for i in ids]

    def make_copy(self, name, template):
        self.op("make_copy", name, template["name"])
        assert template["name"] in self.frozen, (name, self.frozen)
        self.create(name, template["name"])
        self.release(name)
        self.upd = self.pending = 0  # a new database has its own counters

    def rows(self, name, ids):
        self.op("rows", name)
        n = [c[0] for c in self.calls].count("rows")
        for when, f in self.spoil.get("db", ()):  # a change in the database itself, before the n-th reading
            if when == n:
                f(self.dbs[name])
        out = [self.project(self.dbs[name].get(i, {}), wc.ROW_FIELDS) for i in ids]
        for f in self.spoil.get("rows", ()):
            f(self, out)
        return out

    def pages(self, name, ids):
        self.op("pages", name)
        block = {i: n // 3 for n, i in enumerate(self.dbs[name])}
        return {"relpages": 9, "targets": [{"id": i, "ctid": f"({block[i]},1)", "block": block[i], "free": 10}
                                           for i in ids]}

    def chunks(self, name, ids):
        self.op("chunks", name)
        return {i: None for i in ids}

    def sizes(self, name):
        self.op("sizes", name)
        return {"alerts": 1}

    def untouched(self, name, ids):
        self.op("untouched", name)
        rest = {i: r for i, r in self.dbs[name].items() if i not in ids}
        extra = self.spoil.get("alerts", 0)
        real = len(self.dbs[name]) + extra
        alerts = real if self.profile == "tiny" else real - len(self.dbs[name]) + ROWS["full"]
        return {"alerts": alerts, "other_digest": json.dumps(rest, sort_keys=True) + self.spoil.get("digest", "")}

    def blocks(self, name, ids):
        self.op("blocks", name)
        n = [c[0] for c in self.calls].count("blocks")
        extra = self.spoil.get("blocks", 0) if n % 2 == 0 else 0
        return {str(k // 3): {"items": 3 + extra, "free": 9} for k, _ in enumerate(ids)}

    def warm_reads(self, clients, rounds):
        self.op("warm_reads", clients, rounds)
        assert self.server == "cell"
        return [200] * (clients * rounds - len(self.spoil.get("reads", []))) + self.spoil.get("reads", [])

    def keep(self, name, data):
        self.op("keep", name)
        json.dumps(data)
        self.kept[name] = data

    def checkpoint(self):
        self.op("checkpoint")

    def start_server(self, name, tag):
        self.op("start_server", name)
        assert self.server is None
        self.server = name

    def counters(self, name="cell"):
        self.op("counters", name)
        if self.late > 0:
            self.late -= 1
            seen = self.upd - self.pending
        else:
            seen = self.upd
        return {"upd": seen + self.spoil.get("upd", 0) * (self.upd > 0), "hot": seen // 2, "ins": 0, "del": 0,
                "db_reset": None, "autovacuum": 0, "autoanalyze": self.upd // 10, "toast_autovacuum": 0,
                "maintenance_running": 0, "mod_since_analyze": seen, "analyze_above": 10050.0, "dead_estimate": 0,
                "vacuum_above": 20050.0}

    def run_writers(self, plans, tag, boundaries):
        self.op("run_writers", tag)
        db, results, self.pending = self.dbs[self.server], [], 0
        for p in plans:
            reqs = []
            for k, (i, r, ms) in enumerate(wc.planned_requests(len(p["targets"]), p["rounds"], p["base_ms"])):
                uid = f"{tag}-{p['number']}-{k}"
                row = db[p["ids"][i]]
                target = {"text": row["text"], "timeout": row["timeout"], "user": "bench"}
                w = {"value": p["values"][i][r], "receive_id": uid, "create_ms": ms}
                db[p["ids"][i]] = self.duplicate(row, w, target)
                self.upd += 3
                self.pending += 3
                reqs.append([i, r, 201, 10 + 20 * k, 20 + 20 * k, row["id"], uid, ms])
            results.append({"number": p["number"], "start_at": p["start_at"], "base_ms": p["base_ms"],
                            "rounds": p["rounds"], "targets": len(p["targets"]), "planned": p["planned"],
                            "phase_sha256": p["sha256"], "ready_us": -5000, "anchor_us": 5, "closed_after": None,
                            "requests": reqs})
        for f in self.spoil.get("results", ()):
            f(tag, results)
        self.clock += 5
        mark = {"lsn": "0/1", "lsn_bytes": 1, "redo_lsn": "0/0", "checkpoints": 1}
        late = self.spoil.get("late_boundary", False)
        pair = [{"mark": mark, "server_cpu_s": 1.0, "postgres_cpu_s": 1.0, "done_before_start": not late},
                {"mark": dict(mark, lsn="0/1001", lsn_bytes=4097), "server_cpu_s": 5.0, "postgres_cpu_s": 3.0}]
        return results, pair if boundaries else None

    def flushed(self, end):
        self.op("flushed", end)
        return self.spoil.get("flushed", True)

    def scan(self, start, end):
        self.op("scan", start, end)
        return self.spoil.get("fpi", {"images": 10, "bytes": 1000, "alerts_heap_images": 4, "toast_images": 1})

    def uncertified(self):
        self.op("uncertified")
        return {"pg_stat_wal": {}, "read_at": "t"}

    def disk(self, label):
        self.op("disk", label)
        return {"label": label}

    # growth
    def full_row(self, name, ident):
        self.op("full_row", name)
        r = self.dbs[name][ident]
        return {"group": "g", "correlate": [], "origin": "o", "type": "t", "create_time": "c", "customer": None,
                "previous_severity": "p", "trend_indication": "n", "receive_time": "x", "update_time": "u",
                "raw_data": None, "repeat": r.get("repeat", False), "tags": ["a"], "attributes": r["attributes"],
                "last_receive_time": r.get("lrt", "2025-01-01T00:00:00"),
                **{f: r[f] for f in ("id", "resource", "event", "environment", "severity", "status", "service",
                                     "value", "text", "timeout", "duplicate_count", "last_receive_id", "history")}}

    def external(self, targets, name):
        self.op("external", name)
        depths = [len(self.dbs[name][t["id"]]["history"]) for t in targets]
        return {"rows": len(depths), "external": 0, "size": 1, "depth": {"min": min(depths), "max": max(depths)}}

    def write_one(self, name, ident, value, ms, uid):
        row = self.dbs[name][ident]
        new = self.duplicate(row, {"value": value, "receive_id": uid, "create_ms": ms},
                             {"text": row["text"], "timeout": row["timeout"], "user": "bench"})
        new.update(repeat=True, lrt="2025-01-01T00:00:01.005")
        self.dbs[name][ident] = new

    def grow(self, name, targets, k, ms):
        self.op("grow", name, k)
        for t, target in enumerate(targets):
            self.write_one(name, target["id"], wc.grown_value(t, k), ms, f"sql-{name}-{t}-{k}")
        at = wc.micros("2025-01-01T00:00:01.005")
        return {"receive_id": f"sql-{name}-0-{k}", "value": wc.grown_value(0, k), "create_ms": ms,
                "before_us": at - 10, "after_us": at + 10}

    def one_write(self, name, target, value, ms):
        self.op("one_write", name)
        uid = f"real-{ms}"
        self.write_one(name, target["id"], value, ms, uid)
        at = wc.micros("2025-01-01T00:00:01.005") // 1000
        return {"receive_id": uid, "value": value, "create_ms": ms, "start_ms": at - 1, "end_ms": at + 1,
                "last_receive_ms": at, "parsed": [target["id"], uid], "body_ids": [target["id"], uid]}

    # teardown
    def kill_writers(self):
        self.op("kill_writers")

    def stop_server(self):
        self.op("stop_server")
        self.server = None

    def hold(self, name):
        self.op("hold", name)
        return super().hold(name)

    def wait_empty(self, name):
        self.op("wait_empty", name)
        assert name in self.held or not self.ours(name)
        return self.spoil.get("wait_empty") or super().wait_empty(name)

    def drop(self, name):
        self.op("drop", name)
        return super().drop(name)

    def gone(self, name):
        self.op("gone", name)
        return super().gone(name)

    # the stage
    def environment(self):
        return {}

    def close(self):
        self.swept = self.sweep()
        return self.swept

    def disk_peaks(self):
        return {}


def full_cell(**change):
    """A scored cell's record, as run_cell leaves it."""
    c = {"name": "x", "case": "C1", "clients": 8, "problems": [], "population": 2000, "alerts": 100000,
         "before": {"case": "C1", "profiles": ["full"], "planned": 2000, "accepted": 2000},
         "measured": {"case": "C1", "profiles": ["full"], "planned": 4000, "accepted": 4000},
         "settled": {"before_problems": [], "measured_problems": [], "before": {"upd": 6000, "hot": 10},
                     "measured": {"upd": 18000, "hot": 9010}},
         "boundaries": [{"done_before_start": True, "server_cpu_s": 1.0, "postgres_cpu_s": 2.0,
                         "mark": {"lsn_bytes": 1000}},
                        {"server_cpu_s": 9.0, "postgres_cpu_s": 4.0, "mark": {"lsn_bytes": 8001000}}],
         "fpi": {"complete": True, "images": 400, "bytes": 8000}, "teardown": []}
    c = copy.deepcopy(c)
    for path, v in change.items():
        at, keys = c, path.split("__")
        for k in keys[:-1]:
            at = at[int(k)] if isinstance(at, list) else at[k]
        at[keys[-1]] = v
    return c


def self_test():
    # The plan: 30 cells, and the request totals against the constants.
    cells = cell_set("full")
    assert len(cells) == 30 and len({c["name"] for c in cells}) == 30
    count = lambda **k: sum(1 for c in cells if all(c[x] == v for x, v in k.items()))
    assert [count(case=c, clients=8) for c in ("A1", "B", "C1", "Cm", "C100", "FT")] == [3, 3, 6, 3, 3, 3]
    assert [count(case=c, clients=1) for c in ("B", "C1", "FT", "A1")] == [3, 3, 3, 0]
    assert count(template="fresh") == 9 and count(case="C1", template="fresh", clients=8) == 3
    assert [c["template"] for c in cells if c["case"] == "Cm"] == ["agedm"] * 3
    assert cells[0]["name"] == "A1-c8-aged1-r0" and cells[10]["case"] == "B" and cells[20]["case"] == "C1"
    for c in cells:
        assert requests_of(c["case"], c["clients"], wc.TARGETS, "full") == FULL_REQUESTS[(c["case"], c["clients"])]
    assert {(c["case"], c["clients"]) for c in cells} == set(FULL_REQUESTS)
    assert chosen(cells, ["B-c1-aged1-r2", "A1-c8-aged1-r0"]) == [cells[0], *[
        c for c in cells if c["name"] == "B-c1-aged1-r2"]] and chosen(cells, None) == cells
    for bad in (["X"], [], ["A1-c8-aged1-r0"] * 2):
        try:
            chosen(cells, bad)
            raise AssertionError("accepted")
        except SystemExit:
            pass
    assert tiny_requests() == {"growth compared (depth 3)": 2, "aging": 32,
                               "B-c8-aged1-r0": 48, "C1-c8-fresh-r0": 48, "FT-c8-fresh-r0": 32,
                               "B-c1-aged1-r0": 32, "A1-c8-aged1-r0": 48}
    assert sum(tiny_requests().values()) == 242
    check_agreed("abc", "abc", "")
    for agreed, head, changed in (("abc", "abd", ""), ("", "", ""), (None, None, ""), ("abc", "", ""),
                                  ("abc", "abc", " M scripts/bench/write_ops.py")):
        try:
            check_agreed(agreed, head, changed)
            raise AssertionError("accepted")
        except SystemExit:
            pass
    fractions = {str(d): float(d >= 20) for d in range(1, 100)}
    pilot = {"stage": "pilot", "problems": [], "fractions": fractions, "ok": True, "cleanup": [], "agreed": "abc",
             "mid": {"depth": 20, "why": "first crossing of one half from below"}}
    assert read_pilot(pilot, "abc") == 20 and read_pilot(json.loads(json.dumps(pilot)), "abc") == 20
    for change in ({"stage": "cells"}, {"problems": ["x"]}, {"mid": None}, {"mid": {"depth": "20", "why": "x"}},
                   {"mid": {"depth": 21, "why": "first crossing of one half from below"}},
                   {"mid": {"depth": 20, "why": "other"}}, {"ok": False}, {"ok": None}, {"stopped": "x"},
                   {"cleanup": ["x"]}, {"cleanup": None}, {"agreed": "abd"}, {"agreed": None}):
        try:
            read_pilot(dict(pilot, **change), "abc")
            raise AssertionError(f"accepted: {change}")
        except SystemExit:
            pass

    # Counters.
    zero = {"upd": 100, "hot": 50, "ins": 7, "del": 0, "db_reset": "a"}
    assert reconcile(zero, dict(zero, upd=400), 100) == "equal"
    assert reconcile(zero, dict(zero, upd=399), 100) == "short" and reconcile(zero, zero, 1) == "short"
    for change, words in (({"upd": 401}, "another writer: 301"), ({"upd": 400, "ins": 8}, "inserted or deleted"),
                          ({"upd": 400, "del": 1}, "inserted or deleted"), ({"upd": 99}, "upd fell"),
                          ({"upd": 400, "hot": 49}, "hot fell"), ({"upd": 400, "ins": 6}, "ins fell"),
                          ({"upd": 400, "db_reset": "b"}, "were reset")):
        assert words in reconcile(zero, dict(zero, **change), 100), change

    assert (SETTLE_S, SETTLE_LIMIT_S, UPDATES_PER_WRITE, LEAD_S) == (11.0, 20.0, 3, 2.0)

    class Clock:
        def __init__(self, samples):
            self.now, self.samples = 0.0, list(samples)

        def sleep(self, s):
            self.now += s

        def monotonic(self):
            return self.now

        def counters(self):
            self.now += 0.1
            return dict(zero, upd=self.samples.pop(0) if len(self.samples) > 1 else self.samples[0])
    c = Clock([400])
    assert settle(c, zero, 100) == (dict(zero, upd=400), []) and 11.0 <= c.now < 11.5  # waits before it reads
    c = Clock([100, 250, 250, 250, 400])  # two equal readings are not the end
    assert settle(c, zero, 100)[1] == [] and c.now > 12
    c = Clock([399])
    told = settle(c, zero, 100)[1]
    assert "299 row updates of 300" in told[0] and SETTLE_LIMIT_S <= c.now <= SETTLE_LIMIT_S + 1
    c = Clock([500])
    assert "another writer" in settle(c, zero, 100)[1][0] and c.now < 12  # ends at once

    sample = {"autovacuum": 0, "autoanalyze": 1, "toast_autovacuum": 0, "maintenance_running": 0}
    mark = {"redo_lsn": "0/1", "checkpoints": 4}
    sample.update(mod_since_analyze=10050, analyze_above=10050.0, dead_estimate=20050, vacuum_above=20050.0)
    assert flags_of([], (mark, mark)) == [] == flags_of([], None) and flags_of(["x"], (mark, mark)) == ["x"]
    assert flags_of(["x"], (mark, dict(mark, checkpoints=5))) == ["checkpoint", "x"]
    assert flags_of([], (mark, dict(mark, redo_lsn="0/2"))) == ["checkpoint"]
    for f in ("autovacuum", "autoanalyze", "toast_autovacuum"):
        assert maintenance_of(sample, dict(sample, **{f: 9}))["observed"] == [f]
    for pair in ((dict(sample, maintenance_running=1), sample), (sample, dict(sample, maintenance_running=1))):
        assert maintenance_of(*pair)["observed"] == ["maintenance running"]
    # Observed and estimated are apart: many changes are no maintenance, and a run is no estimate.
    still = maintenance_of(sample, sample)
    assert still["observed"] == [] == still["estimated_eligible"] and len(still["raw"]) == 2
    assert still["raw"][0] == sample and sorted(still["raw"][1]) == sorted(sample)
    more = maintenance_of(sample, dict(sample, mod_since_analyze=10051))
    assert (more["observed"], more["estimated_eligible"]) == ([], ["autoanalyze"])
    more = maintenance_of(dict(sample, mod_since_analyze=99999), dict(sample, dead_estimate=20051, autoanalyze=2))
    assert (more["observed"], more["estimated_eligible"]) == (["autoanalyze"], ["autovacuum"])

    # Pages.
    page = {"1": {"items": 5, "free": 10}, "2": {"items": 6, "free": 20}}
    assert block_problems(page, copy.deepcopy(page)) == []
    for change in ({"1": {"items": 6, "free": 10}}, {"2": {"items": 6, "free": 19}}):
        assert len(block_problems(page, {**page, **change})) == 1
    for a, b in (({}, {}), (page, {}), (page, {"1": page["1"]}), (page, {**page, "3": page["1"]})):
        assert "not on the same pages" in block_problems(a, b)[0]
    p0 = {"relpages": 4, "targets": [{"id": i, "ctid": f"({b},{k})", "block": b, "free": f}
                                     for i, b, k, f in (("a", 1, 1, 10), ("b", 1, 2, 10), ("c", 2, 1, 30),
                                                        ("d", 3, 1, 50))]}
    p1 = copy.deepcopy(p0)
    p1["targets"][0].update(ctid="(1,9)")
    p1["targets"][2].update(ctid="(7,1)", block=7)
    s = page_summary(p1, p0)
    assert (s["ctid_changed"], s["block_changed"], s["distinct_blocks"], s["targets"]) == (2, 1, 3, 4)
    assert (s["fullest_block_targets"], s["targets_sharing_a_block"], s["relpages"]) == (2, 2, 4)
    assert s["free_estimate"]["min"] == 10 and s["free_estimate"]["max"] == 50
    assert "ctid_changed" not in page_summary(p0, None)
    one = page_summary({"relpages": 1, "targets": p0["targets"][:1]}, None)
    assert one["free_estimate"]["median"] == 10

    res = [{"number": w, "requests": [[0, 0, 201, 1000 * k, 1000 * k + 500 + w, "a", "b", 1] for k in range(100)]}
           for w in (1, 0)]
    t = timing(res)
    assert t["requests"] == 200 and abs(t["round_s"] - 0.099501) < 1e-9 and t["last_end_us"] == 99501
    assert t["writer_spread_ms"] == [[0.5, 0.5], [0.501, 0.501]] and abs(t["per_s"] - 200 / 0.099501) < 1e-6
    assert percentile(range(100), 0.99) == 99 and percentile(range(100), 0.5) == 50 and percentile([4], 0.99) == 4

    # Scoring: only a whole cell of the full table.
    good = full_cell()
    assert score(good) == (True, []), score(good)
    for change, words in (
            ({"problems": ["p"]}, "p"), ({"case": "C9"}, "no such cell"), ({"clients": 4}, "no such cell"),
            ({"before__profiles": ["tiny"]}, "not the full table's"),
            ({"measured__profiles": ["tiny"]}, "not the full table's"),
            ({"measured__profiles": []}, "not the full table's"), ({"before__case": "B"}, "not the full table's"),
            ({"measured__case": "B"}, "not the full table's"), ({"measured__planned": 48}, "48 planned"),
            ({"measured__accepted": 3999}, "3999 accepted"), ({"before__accepted": 16}, "16 accepted"),
            ({"before": None}, "the before phase is missing"), ({"measured": None}, "the measured phase is missing"),
            ({"population": 1999}, "1999 distinct"), ({"population": None}, "None distinct"),
            ({"population": 16}, "16 distinct"), ({"alerts": 1001}, "1001 alerts"), ({"alerts": 100001}, "alerts in"),
            ({"settled__before_problems": ["x"]}, "before phase are not reconciled"),
            ({"settled__measured_problems": ["x"]}, "measured phase are not reconciled"),
            ({"settled": None}, "not reconciled"), ({"boundaries": None}, "first boundary"),
            ({"boundaries__0__done_before_start": False}, "first boundary"),
            ({"teardown": ["x"]}, "teardown has problems"), ({"teardown": None}, "teardown has problems")):
        told = score(full_cell(**change))
        assert told[0] is False and any(words in m for m in told[1]), (change, told)
    hot = full_cell(case="A1", before__case="A1", measured__case="A1", population=1)
    assert score(hot) == (True, [])
    assert any("1 wanted" in m for m in score(dict(hot, population=2000))[1])
    ft = full_cell(case="FT", before__case="reads", before__planned=400, before__accepted=400, measured__case="FT",
                   measured__planned=2000, measured__accepted=2000)
    assert score(ft) == (True, [])
    assert any("the before phase is not" in m for m in score(dict(ft, before=dict(ft["before"], case="FT")))[1])

    f = figures(good)
    assert f == {"server_cpu_ms_per_write": 2.0, "postgres_cpu_ms_per_write": 0.5,
                 "cluster_wal_insert_bytes_per_write": 2000.0, "fpi_per_write": 0.1, "fpi_bytes_per_write": 2.0,
                 "alerts_row_updates_per_write": 3.0, "alerts_hot_share": 0.75}, f
    # A figure whose interval is not established is absent.
    for change, absent in (({"fpi": None}, "fpi_per_write"), ({"fpi": {"complete": False}}, "fpi_per_write"),
                           ({"fpi": {"complete": None, "images": 1, "bytes": 1}}, "fpi_per_write"),
                           ({"boundaries__0__done_before_start": False}, "server_cpu_ms_per_write"),
                           ({"boundaries__0__done_before_start": False}, "cluster_wal_insert_bytes_per_write"),
                           ({"settled__before_problems": ["x"]}, "alerts_hot_share"),
                           ({"settled__measured_problems": ["x"]}, "alerts_row_updates_per_write"),
                           ({"settled": None}, "alerts_hot_share"), ({"boundaries": None}, "fpi_per_write")):
        assert absent not in figures(full_cell(**change)), (change, absent)

    # The whole check stage on the model: every cell correct, none scored.
    def check_stage(ops):
        record = {"stage": "check", "cells": []}
        stage_check(ops, record, lambda r: None)
        return record
    ops = FakeOps()
    record = check_stage(ops)
    assert record["ok"] and len(record["cells"]) == 5, [(c["name"], c["problems"]) for c in record["cells"]]
    assert all("sizes" not in c and "fpi" not in c and "settled" not in c for c in record["cells"])
    assert all(not c["scored"] for c in record["cells"]) and record["growth"]["problems"] == []
    assert not [c for c in ops.calls if c[0] in ("counters", "sizes", "flushed", "scan")]
    assert ("sleep", SETTLE_S) not in ops.calls
    assert "Plumbing, not a result" in "\n".join(summary(record)) and " 0/1 " in "\n".join(summary(record))
    # One writable copy at a time, and the hold is released only by the next copy.
    names = [c for c in ops.calls if c[0] in ("make_copy", "hold", "wait_empty", "drop", "gone")
             and c[1] == "cell"]
    assert [c[0] for c in names] == ["make_copy", "hold", "wait_empty", "drop", "gone"] * 5, names
    assert "cell" in ops.held and "cell" not in ops.dbs and ops.server is None
    # The stages' calls: a server never runs on a frozen template.
    assert not [c for c in ops.calls if c[0] == "start_server" and c[1] == "fresh"]
    # The measured reads of a cell are the same, in the same order, in every case.
    by_cell, at = [], None
    for c in ops.calls:
        if c[0] == "make_copy" and c[1] == "cell":
            at = []
            by_cell.append(at)
        elif c[0] == "hold":
            at = None
        elif at is not None and c[0] in ("rows", "pages", "chunks", "run_writers", "checkpoint"):
            at.append(c[0])
    for reads in by_cell:
        last = len(reads) - 1 - reads[::-1].index("run_writers")
        assert [r for r in reads[:last] if r != "checkpoint"][-3:] == ["rows", "pages", "chunks"], reads
    # A cell on the aged copy starts with the aging's receive ids: a measured
    # answer that repeats one of them is caught.
    ops = FakeOps()
    fresh = build_fresh(ops, "tiny")
    aged = build_aged(ops, "aged1", fresh, 1, "tiny")
    assert set(aged["ledger"]) == {t["id"] for t in fresh["targets"]}
    assert {len(v) for v in aged["ledger"].values()} == {2}
    assert aged["base_ms"] >= fresh["base_ms"] + 4 and fresh["ledger"] == {}
    used = aged["ledger"]["a0"][0]

    def again(tag, results):
        if tag.endswith("-warm"):
            results[0]["requests"][0][6] = used
    ops.spoil["results"] = [again]
    spec = [c for c in cell_set("tiny") if c["name"] == "B-c8-aged1-r0"][0]
    cell, _ = run_cell(ops, spec, aged)
    assert any("earlier phase is used again" in m for m in cell["problems"]), cell["problems"]
    ops.spoil.clear()
    cell, _ = run_cell(ops, spec, aged)
    assert cell["problems"] == [] and aged["ledger"]["a0"][0] == used and len(aged["ledger"]["a0"]) == 2

    # The grown templates: depth, vacuum every ten statements, base later than the growth.
    ops = FakeOps()
    fresh = build_fresh(ops, "tiny")
    deep = build_aged(ops, "agedm", fresh, 23, "tiny")
    assert len(ops.dbs["agedm"]["a0"]["history"]) == 23 and deep["depth"] == 23
    assert [c[2] for c in ops.calls if c[0] == "grow"] == list(range(22))
    assert deep["targets"][0]["value"] == wc.grown_value(0, 21)
    grows = [c[0] for c in ops.calls if c[0] in ("grow", "vacuum") and c[1] == "agedm"]
    assert grows == (["grow"] * 10 + ["vacuum"]) * 2 + ["grow"] * 2 + ["vacuum"], grows
    hundred = build_aged(ops, "aged100", fresh, 100, "tiny")
    assert len(ops.dbs["aged100"]["a3"]["history"]) == 100 and hundred["base_ms"] > deep["base_ms"]

    # The full profile on the model: counters, settling, scoring, figures.
    def full(**kw):
        ops = FakeOps("full", **kw)
        fresh = build_fresh(ops, "full")
        return ops, {"fresh": fresh, "aged1": build_aged(ops, "aged1", fresh, 1, "full")}
    specs = {c["name"]: c for c in cell_set("full")}
    for name in ("A1-c8-aged1-r0", "B-c1-aged1-r0", "C1-c8-fresh-r0", "FT-c8-fresh-r0", "FT-c1-fresh-r0"):
        ops, templates = full(late=0)
        cell, overrun = run_cell(ops, specs[name], templates[specs[name]["template"]])
        assert cell["scored"] and overrun is None, (name, cell["unscored_because"][:3])
        assert cell["figures"]["alerts_row_updates_per_write"] == 3.0 and cell["flags"] == ["autoanalyze"]
        before, measured = FULL_REQUESTS[(cell["case"], cell["clients"])]
        assert (cell["before"]["accepted"], cell["measured"]["accepted"]) == (before, measured)
        assert cell["sizes"] == {"before": {"alerts": 1}, "after": {"alerts": 1}} and cell["retention"]["targets"] == (
            1 if name.startswith("A1") else 2000)
        assert sorted(cell["pages"]) == ["cell end", "cell start", "measured start"] and cell["fpi"]["images"] == 10
        order = [c[0] for c in ops.calls]
        start = len(order) - 1 - order[::-1].index("start_server")
        tail = order[start:]
        first = tail.index("warm_reads" if name.startswith("FT") else "run_writers")
        second = tail.index("run_writers", first + 1)
        # Between the two phases: the settling wait, then the observers, then (FT) the checkpoint.
        between = [c for c in tail[first + 1:second] if c != "sleep"]
        assert between[0] == "counters" and between[1:5] == ["rows", "pages", "chunks", "sizes"], between
        assert ("checkpoint" in between) == name.startswith("FT") and tail[first + 1] == "sleep"
        if name.startswith("FT"):
            assert between[-1] == "checkpoint" and "blocks" in between
        after = [c for c in tail[second + 1:] if c != "sleep"]
        assert after[:4] == ["counters", "flushed", "scan", "uncertified"], after[:5]
    # A late counter is waited for; a counter that stays late leaves the cell unscored.
    ops, templates = full()
    ops.late = 4
    cell, _ = run_cell(ops, specs["B-c8-aged1-r0"], templates["aged1"])
    assert cell["scored"], cell["unscored_because"]
    ops, templates = full()
    ops.late = 10 ** 6
    cell, _ = run_cell(ops, specs["B-c8-aged1-r0"], templates["aged1"])
    assert not cell["scored"] and any("not reconciled" in m for m in cell["unscored_because"])
    assert "measured" not in cell and cell["teardown"] == []  # the dependent round is not run
    for key, v, words in (("upd", 1, "another writer"), ("late_boundary", True, "first boundary"),
                          ("digest", "x", None)):
        ops, templates = full()
        if key != "digest":
            ops.spoil[key] = v
        cell, _ = run_cell(ops, specs["C1-c8-fresh-r0"], templates["fresh"])
        assert cell["scored"] is (key == "digest"), (key, cell["unscored_because"])
        assert words is None or any(words in m for m in cell["unscored_because"]), cell["unscored_because"]

    # A spoiled database, seen by the cell's own checks.
    def spoiled(name, template, words, **spoil):
        ops = FakeOps()
        fresh = build_fresh(ops, "tiny")
        templates = {"fresh": fresh, "aged1": build_aged(ops, "aged1", fresh, 1, "tiny")}
        ops.spoil.update(spoil)
        spec = [c for c in cell_set("tiny") if c["name"] == name][0]
        cell, _ = run_cell(ops, spec, templates[template])
        assert any(words in m for m in cell["problems"]), (words, cell["problems"])
        assert cell["teardown"] == [] and "cell" not in ops.dbs
    spoiled("FT-c8-fresh-r0", "fresh", "the reads changed the page", blocks=1)
    spoiled("FT-c8-fresh-r0", "fresh", "15 of 16 answered 200", reads=[500])

    def once(n, change):
        """Spoil the n-th reading of the rows in a cell."""
        seen = []

        def f(ops, rows):
            seen.append(1)
            if len(seen) == n:
                change(rows)
        return [f]
    spoiled("C1-c8-fresh-r0", "fresh", "distinct alerts in the database", rows=once(1, lambda r: r.pop()))
    spoiled("C1-c8-fresh-r0", "fresh", "intended order", rows=once(1, lambda r: r.reverse()))
    spoiled("C1-c8-fresh-r0", "fresh", "duplicate_count", rows=once(
        2, lambda r: r[3].update(duplicate_count=99)))
    spoiled("C1-c8-fresh-r0", "fresh", "distinct alerts in the database", rows=once(3, lambda r: r.pop()))
    # A column that no reading has by name is changed in the database itself,
    # in a target that the cell does not write: A1's others and FT's targets.
    def metadata(ident):
        return lambda rows: rows[ident].update(attributes={"ip": "other"})
    spoiled("FT-c8-fresh-r0", "fresh", "the reads changed a target", db=[(2, metadata("a2"))])
    for n in (2, 3):
        spoiled("A1-c8-aged1-r0", "aged1", "a target that A1 does not write changed", db=[(n, metadata("a5"))])
        spoiled("A1-c8-aged1-r0", "aged1", "a row that the cell does not write changed", db=[(n, metadata("a5"))])
    spoiled("A1-c8-aged1-r0", "aged1", "a row that the cell does not write changed", db=[(3, metadata("a17"))])
    # The digest alone: every row but the one that A1 writes is in it.
    ops = FakeOps()
    fresh = build_fresh(ops, "tiny")
    aged = build_aged(ops, "aged1", fresh, 1, "tiny")
    asked = []
    real_untouched = ops.untouched
    ops.untouched = lambda name, ids: asked.append(list(ids)) or real_untouched(name, ids)
    for name_, t in (("A1-c8-aged1-r0", aged), ("B-c8-aged1-r0", aged), ("FT-c8-fresh-r0", fresh)):
        run_cell(ops, [c for c in cell_set("tiny") if c["name"] == name_][0], t)
    assert [len(i) for i in asked] == [1, 1, 16, 16, 16, 16] and asked[0] == ["a0"]
    # A reading has the live query's columns, and one row's digest is of all of it.
    got = ops.target_rows("fresh", ["a1"])[0]
    assert sorted(got) == sorted(wc.TARGET_FIELDS) and "attributes" not in got
    assert sorted(ops.rows("fresh", ["a1"])[0]) == sorted(wc.ROW_FIELDS)

    def digest_late(ops, rows):
        ops.spoil["digest"] = "changed"
    spoiled("B-c8-aged1-r0", "aged1", "a row that the cell does not write changed", rows=[digest_late])

    def more_late(ops, rows):
        ops.spoil["alerts"] = 1
    spoiled("B-c8-aged1-r0", "aged1", "an alert was made or lost", rows=[more_late])

    def bad_status(tag, results):
        results[0]["requests"][0][2] = 500
    spoiled("B-c8-aged1-r0", "aged1", "status 500", results=[bad_status])
    spoiled("B-c8-aged1-r0", "aged1", "B-c8-aged1-r0-measured: writer 0 target 0 round 0: status 500", results=[
        lambda tag, results: bad_status(tag, results) if tag.endswith("-measured") else None])

    # A cell with a wrong population does not start its writers, and a failed
    # warm-up does not start the measured round.
    for spoil, phases in (({"rows": once(1, lambda r: r.reverse())}, 0), ({"results": [bad_status]}, 1),
                          ({"rows": once(2, lambda r: r[0].update(duplicate_count=9))}, 1)):
        ops = FakeOps()
        fresh = build_fresh(ops, "tiny")
        ops.spoil.update(spoil)
        cell, _ = run_cell(ops, [c for c in cell_set("tiny") if c["name"] == "C1-c8-fresh-r0"][0], fresh)
        assert sum(1 for c in ops.calls if c[0] == "run_writers") == phases and not cell["scored"], spoil
        assert cell["problems"] and "measured" not in cell
        assert not any(m.startswith("stopped") for m in cell["problems"]), cell["problems"]
    # A failed measured round ends the cell there, with no join and no error.
    ops = FakeOps()
    fresh = build_fresh(ops, "tiny")
    ops.spoil["results"] = [lambda tag, results: bad_status(tag, results) if tag.endswith("-measured") else None]
    cell, _ = run_cell(ops, [c for c in cell_set("tiny") if c["name"] == "C1-c8-fresh-r0"][0], fresh)
    assert cell["problems"] and not any(m.startswith("stopped") for m in cell["problems"]), cell["problems"]
    assert "timing" not in cell and "sizes" not in cell and "retention" not in cell
    # The measured round is planned after the warm-up's last createTime and
    # checked against it; FT's starts at the template's own base.
    real_phase, asked = run_phase, []

    def spy(ops, *args, **kw):
        asked.append(args)
        return real_phase(ops, *args, **kw)
    globals()["run_phase"] = spy
    try:
        ops = FakeOps()
        fresh = build_fresh(ops, "tiny")
        for name in ("C1-c8-fresh-r0", "FT-c8-fresh-r0"):
            run_cell(ops, [c for c in cell_set("tiny") if c["name"] == name][0], fresh)
    finally:
        globals()["run_phase"] = real_phase
    assert [(a[0], a[2]) for a in asked] == [("C1", False), ("C1", True), ("FT", True)]
    assert asked[0][4] == asked[2][4] == fresh["base_ms"] and asked[1][4] == fresh["base_ms"] + 2
    assert asked[0][6] is None and asked[2][6] is None and len(asked[1][6]) == 8
    # The measured round's own checks.
    spoiled("C1-c8-fresh-r0", "fresh", "a3: duplicate_count", rows=once(3, lambda r: r[3].update(duplicate_count=99)))
    # FT: a failed read starts no writer; its blocks and its target list are kept.
    ops = FakeOps()
    fresh = build_fresh(ops, "tiny")
    ft_spec = [c for c in cell_set("tiny") if c["name"] == "FT-c8-fresh-r0"][0]
    cell, _ = run_cell(ops, ft_spec, fresh)
    assert cell["problems"] == [] and set(ops.kept["blocks-FT-c8-fresh-r0.json"]) == {"before", "after"}
    assert len(ops.kept["targets-fresh.json"]) == 16 and sorted(ops.kept["targets-fresh.json"][3]) == [
        "ctid", "event", "id", "severity", "status"]
    assert cell["before"] == {"case": "reads", "profiles": ["tiny"], "planned": 16, "accepted": 16}
    ops.calls, ops.spoil["reads"] = [], [500]
    cell, _ = run_cell(ops, ft_spec, fresh)
    assert cell["before"]["accepted"] == 15 and not [c for c in ops.calls if c[0] == "run_writers"]
    assert ("warm_reads", 8, 2) in ops.calls
    ops, templates = full()
    real_counters = ops.counters
    seen_counters = []

    def one_more(name="cell"):
        seen_counters.append(1)
        sample = real_counters(name)
        return dict(sample, upd=sample["upd"] + 1) if len(seen_counters) == 3 else sample
    ops.counters = one_more
    cell, _ = run_cell(ops, specs["C1-c8-fresh-r0"], templates["fresh"])
    assert any(m.startswith("measured: another writer") for m in cell["problems"]) and not cell["scored"]
    # The time is over in a cell that ends clean: the run ends, and no other cell starts.
    ops = FakeOps()
    fresh = build_fresh(ops, "tiny")
    aged = build_aged(ops, "aged1", fresh, 1, "tiny")
    ops.fail, ops.error = ("checkpoint", 1), Overrun
    saved = []
    try:
        run_cells(ops, cell_set("tiny"), {"fresh": fresh, "aged1": aged}, lambda c: saved.append(len(c)))
        raise AssertionError("went on")
    except Overrun:
        assert saved == [1] and "cell" not in ops.dbs
    # An aging that fails a check stops the suite, and so does one whose
    # counters are not complete; a template with a history that cannot be a start too.
    for profile, spoil, words in (
            ("tiny", {"results": [bad_status]}, "status 500"),
            ("full", {"upd": 1}, "another writer"), ("full", {"late": 10 ** 6}, "row updates of")):
        ops = FakeOps(profile)
        fresh = build_fresh(ops, profile)
        ops.late = spoil.pop("late", 0)
        ops.spoil.update(spoil)
        try:
            build_aged(ops, "aged1", fresh, 1, profile)
            raise AssertionError("went on")
        except SuiteStop as e:
            assert "the aging failed" in str(e) and words in str(e), e
        assert "aged1" not in ops.dbs and "aged1" not in ops.frozen
    ops = FakeOps()
    real_target_rows = ops.target_rows
    ops.target_rows = lambda name, ids: [dict(r, value="other") for r in real_target_rows(name, ids)]
    try:
        build_fresh(ops, "tiny")
        raise AssertionError("went on")
    except SuiteStop as e:
        assert "newest entry is not the row's" in str(e)
    for what in ("stop_server", "kill_writers"):
        ops = FakeOps()
        fresh = build_fresh(ops, "tiny")
        setattr(ops, what, lambda: "it was killed")
        try:
            build_aged(ops, "aged1", fresh, 1, "tiny")
            raise AssertionError("went on")
        except SuiteStop as e:
            assert "it was killed" in str(e)
    # A scored cell in the check stage is itself a failure of that stage.
    keep_score = globals()["score"]
    globals()["score"] = lambda cell: (True, [])
    globals()["figures"], keep_figures = (lambda cell: {}), globals()["figures"]
    try:
        assert check_stage(FakeOps())["ok"] is False
    finally:
        globals()["score"], globals()["figures"] = keep_score, keep_figures
    for part in ("growth", "problems", "teardown"):
        ops = FakeOps()
        if part == "growth":
            real_row_ = ops.full_row
            ops.full_row = lambda name, i, f=real_row_: dict(f(name, i), **({"origin": "x"} if name == "real" else {}))
            assert check_stage(ops)["ok"] is False
        elif part == "problems":
            ops.spoil["blocks"] = 1
            bad_record = check_stage(ops)
            assert bad_record["ok"] is False
            assert "- FAILED FT-c8-fresh-r0: " in "\n".join(summary(bad_record))

    # Every operation of a cell fails once, in both profiles, as an error and
    # as the end of the time: the teardown runs whole, the copy is gone, and
    # the error is in the record.
    ops = FakeOps()
    fresh = build_fresh(ops, "tiny")
    real_pages = ops.pages
    moved = []

    def one_moves(name, ids):
        moved.append(1)
        out = real_pages(name, ids)
        if len(moved) == 2:
            out["targets"][1]["ctid"] = "(7,7)"
        return out
    ops.pages = one_moves
    cell, _ = run_cell(ops, ft_spec, fresh)
    assert "the reads changed a target" in cell["problems"]
    steps = ["kill_writers", "stop_server", "hold", "wait_empty", "drop", "gone"]
    for profile, name in (("tiny", "FT-c8-fresh-r0"), ("tiny", "A1-c8-aged1-r0"), ("full", "FT-c8-fresh-r0")):
        spec = {c["name"]: c for c in cell_set(profile)}[name]
        base = FakeOps(profile)
        fresh = build_fresh(base, profile)
        templates = {"fresh": fresh, "aged1": build_aged(base, "aged1", fresh, 1, profile)}
        probe = copy.deepcopy(base)
        probe.calls = []
        run_cell(probe, spec, templates[spec["template"]])
        kinds = {}
        for c in probe.calls:
            kinds[c[0]] = kinds.get(c[0], 0) + 1
        for op, n in kinds.items():
            # The full model is slow: there the first and the last call of each kind.
            for k in range(1, n + 1) if profile == "tiny" else sorted({1, n}):
                for error in (RuntimeError, Overrun) if profile == "tiny" else (RuntimeError,):
                    ops = copy.deepcopy(base)
                    ops.calls, ops.fail, ops.error = [], (op, k), error
                    cell, overrun = run_cell(ops, spec, templates[spec["template"]])
                    done = [c[0] for c in ops.calls if c[0] in steps]
                    assert done == steps, (op, k, done)
                    assert (overrun is not None) == (error is Overrun), (op, k, error)
                    if op in ("flushed", "scan") and error is RuntimeError:  # the one figure is withheld
                        assert cell["scored"] and "fpi_per_write" not in cell["figures"], (op, k)
                        assert cell["fpi"]["withheld"] == f"{op} failed" and cell["teardown"] == []
                        continue
                    assert not cell["scored"] and (cell["problems"] or cell["teardown"]), (op, k)
                    if op not in steps:
                        assert "cell" not in ops.dbs and ops.server is None and cell["teardown"] == [], (op, k)
                    else:
                        assert cell["teardown"], (op, k)
                        try:
                            ops.fail = None
                            run_cells(FakeFail(ops, cell, overrun), [spec], templates, lambda c: None)
                            raise AssertionError("went on")
                        except (SuiteStop, Overrun):
                            pass
    # A copy that stays, or a backend that stays: no further cell.
    for spoil in ("stuck", "wait_empty"):
        ops = FakeOps()
        fresh = build_fresh(ops, "tiny")
        templates = {"fresh": fresh, "aged1": build_aged(ops, "aged1", fresh, 1, "tiny")}
        if spoil == "stuck":
            ops.stuck = True
        else:
            ops.spoil["wait_empty"] = "a backend is left"
        saved = []
        try:
            run_cells(ops, cell_set("tiny"), templates, lambda c: saved.append(len(c)))
            raise AssertionError("went on")
        except SuiteStop as e:
            assert "B-c8-aged1-r0" in str(e)
        assert saved == [1] and [c for c in ops.calls if c[0] == "make_copy" and c[1] == "cell"] == [
            ("make_copy", "cell", "aged1")]

    # A template that is not whole does not stay, and the suite stops.
    for error in (RuntimeError, Overrun):
        for fail in (("make_copy", 1), ("run_writers", 1), ("target_rows", 1), ("target_rows", 2), ("target_rows", 3),
                     ("pages", 1), ("start_server", 1), ("grow", 2), ("stop_server", 1), ("vacuum", 1),
                     ("kill_writers", 1), ("freeze", 1)):
            ops = FakeOps()
            fresh = build_fresh(ops, "tiny")
            ops.error = error
            ops.fail = (fail[0], fail[1] + sum(1 for c in ops.calls if c[0] == fail[0]))
            try:
                build_aged(ops, "aged1", fresh, 4, "tiny")
                raise AssertionError("went on")
            except error:
                assert "aged1" not in ops.dbs and ops.server is None, fail
                assert ("aged1" in ops.held) == (fail[0] != "make_copy") and ops.calls[-1][0] == "gone", fail
    ops = FakeOps()
    fresh = build_fresh(ops, "tiny")
    ops.fail, ops.spoil["wait_empty"] = ("run_writers", 1), "a backend is left"
    try:
        build_aged(ops, "aged1", fresh, 1, "tiny")
        raise AssertionError("went on")
    except SuiteStop as e:
        assert "its teardown" in str(e)
    ops = FakeOps()
    fresh = build_fresh(ops, "tiny")
    ops.spoil["freeze"] = "a session is left"
    try:
        build_aged(ops, "aged1", fresh, 1, "tiny")
        raise AssertionError("went on")
    except SuiteStop as e:
        assert "not closed" in str(e)
    ops = FakeOps()
    ops.make_base("fresh")
    for ids, words in ((["a0"] * 16, "distinct"), ([f"a{i}" for i in range(15)], "15 distinct")):
        try:
            freeze(ops, "fresh", ids, {}, "tiny", None, 1)
            raise AssertionError("went on")
        except SuiteStop as e:
            assert words in str(e), e
    for rows in ([], [{"history": [{"update_time": None}]}]):
        try:
            first_base(rows)
            raise AssertionError("accepted")
        except SuiteStop:
            pass
    for which in ("sql", "real"):
        ops = FakeOps()
        fresh = build_fresh(ops, "tiny")
        real_gone = ops.gone
        ops.gone = lambda name: real_gone(name) or ("stays" if name == which else None)
        try:
            compare_growth(ops, fresh, 3)
            raise AssertionError("went on")
        except SuiteStop as e:
            assert "not gone" in str(e)
        assert [c for c in ops.calls if c[0] == "make_copy"] == [
            ("make_copy", n, "fresh") for n in (("sql",) if which == "sql" else ("sql", "real"))]
    ops = FakeOps()
    fresh = build_fresh(ops, "tiny")
    real_row = ops.full_row
    ops.full_row = lambda name, i: dict(real_row(name, i), **({"origin": "x"} if name == "real" else {}))
    assert any("do not start equal" in m for m in compare_growth(ops, fresh, 3)["problems"])
    # A failure inside a scratch copy: it is dropped whole, and the error stays;
    # with a copy that is not gone the suite stops and names both.
    for error in (RuntimeError, Overrun):
        for fail in (("make_copy", 1), ("make_copy", 2), ("grow", 2), ("external", 2), ("full_row", 3),
                     ("start_server", 1), ("one_write", 1), ("hold", 2), ("stop_server", 2), ("drop", 3)):
            ops = FakeOps()
            fresh = build_fresh(ops, "tiny")
            ops.error, ops.fail = error, (fail[0], fail[1] + (sum(1 for c in ops.calls if c[0] == fail[0])))
            try:
                compare_growth(ops, fresh, 3)
                got = None
            except (RuntimeError, SuiteStop, Overrun) as e:
                got = type(e)
            steps_ = fail[0] in ("hold", "stop_server", "drop")
            if fail in (("hold", 2), ("stop_server", 2)):
                want = Overrun if error is Overrun else SuiteStop
            elif steps_:
                want = None  # there is no third teardown
            else:
                want = error
            assert got is want, (fail, error, got)
            if fail != ("hold", 2):
                assert set(ops.dbs) == {"fresh"}, (fail, ops.dbs.keys())
                assert ops.server is None or fail[0] == "stop_server", fail
    ops = FakeOps()
    fresh = build_fresh(ops, "tiny")
    ops.fail, ops.stuck = ("grow", 1), True
    try:
        compare_growth(ops, fresh, 3)
        raise AssertionError("went on")
    except SuiteStop as e:
        assert "still exists" in str(e) and "grow failed" in str(e)
    ops = FakeOps()
    fresh = build_fresh(ops, "tiny")
    assert external_frozen(ops, fresh) == (0.0, 1) and set(ops.dbs) == {"fresh"}
    # The base is later than the newest history entry of any target.
    newest = wc.micros(ops.dbs["fresh"]["a7"]["history"][0]["update_time"]) // 1000
    assert newest > wc.micros(ops.dbs["fresh"]["a0"]["history"][0]["update_time"]) // 1000 + 60000
    assert fresh["base_ms"] == newest + 1000

    # The growth comparison: each changed copy must be caught.
    target = {"id": "a1", "event": "E", "severity": "major", "status": "open", "text": "t", "user": "bench",
              "timeout": 86400}
    seed = wc.model_alert(1, 1, 1_764_000_000_000)
    at = wc.micros("2025-01-01T00:00:01.005")

    def wide(row, **more):
        return {"resource": "r", "environment": "P", "group": "g", "correlate": [], "origin": "o", "type": "t",
                "create_time": "c", "customer": None, "previous_severity": "p", "trend_indication": "n",
                "receive_time": "x", "update_time": "u", "raw_data": None, "repeat": True, "tags": ["b", "a"],
                "attributes": {"ip": "i"}, "service": ["w"], "text": "t", "timeout": 86400,
                "last_receive_time": "2025-01-01T00:00:01.005", **row, **more}
    template = wide(seed, repeat=False, last_receive_time="2025-01-01T00:00:00")
    base = 1_764_000_010_000
    rows_, writes = [], []
    for tag in ("real", "sql"):
        row, ws = copy.deepcopy(seed), []
        for k in range(3):
            w = {"value": wc.grown_value(0, k), "receive_id": f"{tag}-{k}", "create_ms": base + k}
            row = wc.model_duplicate(row, w, target)
            ws.append(dict(w, start_ms=at // 1000 - 1, end_ms=at // 1000 + 1, last_receive_ms=at // 1000,
                           parsed=["a1", w["receive_id"]], body_ids=["a1", w["receive_id"]]) if tag == "real"
                      else dict(w, before_us=at - 900, after_us=at + 900))
        rows_.append(wide(row))
        writes.append(ws)
    rows_[1]["tags"] = ["a", "b"]  # no order

    def grown(change=lambda t, r, s, rw, sw: None):
        args = [copy.deepcopy(x) for x in (template, rows_[0], rows_[1], writes[0], writes[1])]
        change(*args)
        return synthetic_problems(*args, target)
    assert grown() == [], grown()
    assert len(NOT_WRITTEN) + len(WRITTEN_EQUAL) + len(APART) == 28 == len(template)
    for f in NOT_WRITTEN:
        assert any(m.startswith(f) for m in grown(lambda t, r, s, rw, sw: r.__setitem__(f, "zz"))), f
        assert any(m.startswith(f) for m in grown(lambda t, r, s, rw, sw: s.__setitem__(f, "zz"))), f
    for f in (*WRITTEN_EQUAL, "tags", "last_receive_id", "last_receive_time"):
        bad = ["zz"] if f == "tags" else "zz"
        assert grown(lambda t, r, s, rw, sw: r.__setitem__(f, bad)), f
        assert grown(lambda t, r, s, rw, sw: s.__setitem__(f, bad)), f
        if f in WRITTEN_EQUAL and f != "attributes":  # both rows changed alike
            assert grown(lambda t, r, s, rw, sw: (r.__setitem__(f, bad), s.__setitem__(f, bad))), f
    for name, change in {
            "a new column": lambda t, r, s, rw, sw: r.__setitem__("extra", 1),
            "a column absent": lambda t, r, s, rw, sw: s.pop("tags"),
            "a tag twice": lambda t, r, s, rw, sw: s.__setitem__("tags", ["a", "a", "b"]),
            "a request less": lambda t, r, s, rw, sw: rw.pop(),
            "no writes": lambda t, r, s, rw, sw: (rw.clear(), sw.clear()),
            "another value": lambda t, r, s, rw, sw: sw[0].__setitem__("value", "z"),
            "another createTime": lambda t, r, s, rw, sw: sw[0].__setitem__("create_ms", 1),
            "a history entry lost": lambda t, r, s, rw, sw: s["history"].pop(),
            "a history entry of the real row lost": lambda t, r, s, rw, sw: r["history"].pop(1),
            "a history field": lambda t, r, s, rw, sw: s["history"][1].__setitem__("user", "x"),
            "an id twice": lambda t, r, s, rw, sw: sw[1].__setitem__("receive_id", "sql-0"),
            "the template's id": lambda t, r, s, rw, sw: sw[0].__setitem__("receive_id", "seed-1-0"),
            "one id in both rows": lambda t, r, s, rw, sw: (
                sw[0].__setitem__("receive_id", "real-0"), s["history"][2].__setitem__("id", "real-0")),
            "the tail's id": lambda t, r, s, rw, sw: rw[0].__setitem__("parsed", ["a1", "zz"]),
            "the body's id": lambda t, r, s, rw, sw: rw[0].__setitem__("body_ids", ["a1", "zz"]),
            "both not the write's": lambda t, r, s, rw, sw: rw[0].update(parsed=["a1", "z"], body_ids=["a1", "z"]),
            "both another alert's": lambda t, r, s, rw, sw: rw[0].update(
                parsed=["a2", "real-0"], body_ids=["a2", "real-0"]),
            "no id": lambda t, r, s, rw, sw: rw[0].update(parsed=["a1", None], body_ids=["a1", None]),
            "before the request": lambda t, r, s, rw, sw: rw[1].__setitem__("start_ms", at // 1000 + 1),
            "after the request": lambda t, r, s, rw, sw: rw[1].__setitem__("end_ms", at // 1000 - 1),
            "a time that falls": lambda t, r, s, rw, sw: rw[0].update(
                end_ms=at // 1000 + 9, last_receive_ms=at // 1000 + 5),
            "the statement's start": lambda t, r, s, rw, sw: sw[-1].__setitem__("before_us", at + 1000),
            "the statement's end": lambda t, r, s, rw, sw: sw[-1].__setitem__("after_us", at - 1),
            "the last read time": lambda t, r, s, rw, sw: rw[-1].update(
                last_receive_ms=at // 1000 + 1)}.items():
        assert grown(change), f"not caught: {name}"
    for words, change in (
            ("the value or createTime differs", lambda t, r, s, rw, sw: sw[0].__setitem__("value", "z")),
            ("the value or createTime differs", lambda t, r, s, rw, sw: sw[0].__setitem__("create_ms", 1)),
            ("synthetic: generated ids are not fresh",
             lambda t, r, s, rw, sw: sw[1].__setitem__("receive_id", "sql-0")),
            ("synthetic: generated ids are not fresh", lambda t, r, s, rw, sw: sw[1].__setitem__("receive_id", None)),
            ("real: generated ids are not fresh", lambda t, r, s, rw, sw: rw[0].__setitem__("receive_id", "a1")),
            ("real: generated ids are not fresh", lambda t, r, s, rw, sw: rw[0].__setitem__("receive_id", "seed-1-0")),
            ("a generated id is in both rows", lambda t, r, s, rw, sw: sw[0].__setitem__("receive_id", "real-0")),
            ("real: the tags are not", lambda t, r, s, rw, sw: r.__setitem__("tags", ["a"])),
            ("last_receive_id is not the newest", lambda t, r, s, rw, sw: s.__setitem__("last_receive_id", "sql-0")),
            ("last_receive_id is not the newest", lambda t, r, s, rw, sw: r.__setitem__("last_receive_id", "real-0")),
            ("real: history differs", lambda t, r, s, rw, sw: r["history"].pop(1)),
            ("synthetic: history differs", lambda t, r, s, rw, sw: s["history"].pop(1)),
            ("the real last_receive_time is not", lambda t, r, s, rw, sw: rw[-1].update(
                last_receive_ms=at // 1000 + 1)),
            ("last_receive_time is outside the request", lambda t, r, s, rw, sw: rw[1].__setitem__("end_ms", 1)),
            ("last_receive_time fell", lambda t, r, s, rw, sw: rw[0].update(
                end_ms=at // 1000 + 9, last_receive_ms=at // 1000 + 5)),
            ("outside its statement", lambda t, r, s, rw, sw: sw[-1].__setitem__("after_us", at - 1)),
            ("outside its statement", lambda t, r, s, rw, sw: s.__setitem__("last_receive_time", "zz")),
            ("status: 'x', 'open' expected", lambda t, r, s, rw, sw: (
                r.__setitem__("status", "x"), s.__setitem__("status", "x"))),
            ("the ids of the tail", lambda t, r, s, rw, sw: rw[0].__setitem__("parsed", ["a1", "zz"])),
            ("its receive id is not the answer's", lambda t, r, s, rw, sw: rw[0].update(
                parsed=["a1", "z"], body_ids=["a1", "z"])),
            ("synthetic: columns in no class", lambda t, r, s, rw, sw: s.pop("tags")),
            ("2 real requests, 3 statements", lambda t, r, s, rw, sw: rw.pop()),
            ("0 real requests", lambda t, r, s, rw, sw: (rw.clear(), sw.clear()))):
        assert any(words in m for m in grown(change)), (words, grown(change))
    # A write inside the millisecond that the statement began in is accepted.
    assert grown(lambda t, r, s, rw, sw: sw[-1].__setitem__("before_us", at + 700)) == []

    # The limit: the first expiry ends the stage in its own teardown, the second ends the process.
    ended = []
    spec = cell_set("tiny")[0]
    ops = FakeOps()
    fresh = build_fresh(ops, "tiny")
    aged = build_aged(ops, "aged1", fresh, 1, "tiny")
    ops.checkpoint = lambda: time.sleep(5)
    with Deadline(0.05, 30, lambda: ended.append(1)) as d:
        cell, overrun = run_cell(ops, spec, aged)
    assert isinstance(overrun, Overrun) and d.expired and not ended and "cell" not in ops.dbs
    assert cell["teardown"] == [] and not cell["scored"]
    # In the cleanup nothing is raised; its own limit ends the process.
    quiet = []
    with Deadline(0.05, 0.1, lambda: quiet.append(1)) as d:
        d.cleanup()
        time.sleep(0.07)
        assert not quiet and d.expired
        d.cleanup()  # does not start again
        time.sleep(0.07)
        assert quiet == [1]
    with Deadline(0.05, 0.05, lambda: ended.append(1)):
        try:
            time.sleep(5)
        except Overrun:
            time.sleep(0.3)
    assert ended == [1] and signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    assert set(STAGE_LIMITS) == {"check", "pilot", "cells"} and STAGE_LIMITS["check"] == (240, 60) and LEAD_S < 5

    class Live:
        """write_ops as run_stage() sees it."""

        def __init__(self, work=None, start=None, close=None):
            self.killed, self.closed, self.start, self.close_, self.exited = 0, 0, start, close, 0

        def LiveOps(self, out, profile, rows):
            if self.start:
                raise self.start
            live = self

            class Ops:
                def environment(self):
                    return {}

                def close(self):
                    live.closed += 1
                    return live.close_() if live.close_ else []

                def disk_peaks(self):
                    return {}
            return Ops()

        def kill_children(self):
            self.killed += 1
            return []

        def kill_and_exit(self):
            self.exited += 1

    def stage(work, limits=(5, 5), **kw):
        live, rec = Live(**kw), {"ok": False}
        return run_stage(live, "out", "tiny", rec, work(rec), limits), live, rec

    def fine(rec):
        return lambda ops: rec.update(ok=True)

    def boom(error):
        def make(rec):
            def work(ops):
                rec["ok"] = True
                raise error
            return work
        return make
    status, live, rec = stage(fine)
    assert (status, live.closed, live.killed, rec["cleanup"], "stopped" in rec) == (0, 1, 1, [], False)
    for error in (RuntimeError("x"), SuiteStop("x"), Overrun("x"), SystemExit("x")):
        status, live, rec = stage(boom(error))
        assert (status, live.closed, live.killed, rec["ok"]) == (1, 1, 1, False) and "x" in rec["stopped"], error
    status, live, rec = stage(fine, start=RuntimeError("no server"))
    assert (status, live.closed, live.killed) == (1, 0, 1) and "no server" in rec["stopped"]
    status, live, rec = stage(fine, close=lambda: ["a database stays"])
    assert status == 1 and rec["cleanup"] == ["a database stays"] and rec["ok"] is False

    def bad_close():
        raise RuntimeError("close failed")
    status, live, rec = stage(fine, close=bad_close)
    assert status == 1 and live.killed == 1 and "close failed" in rec["stopped"] and rec["cleanup"]
    # The work takes almost all of its time and the cleanup more than what is
    # left of it: the cleanup is not interrupted (found by a reviewing subagent).
    late = []

    def slow_close():
        time.sleep(0.3)
        late.append(1)
        return []
    status, live, rec = stage(lambda rec: lambda ops: (time.sleep(0.1), rec.update(ok=True)), (0.2, 5),
                              close=slow_close)
    assert (status, late, live.exited, rec["ok"]) == (0, [1], 0, True), rec
    # The work is over its time: stopped, cleaned up; a cleanup over its own time ends the process.
    status, live, rec = stage(lambda rec: lambda ops: time.sleep(5), (0.05, 5))
    assert (status, live.closed, live.exited) == (1, 1, 0) and "over 0.05 s" in rec["stopped"]
    status, live, rec = stage(fine, (5, 0.05), close=lambda: time.sleep(0.2) or [])
    assert live.exited == 1

    # The cells stage and the pilot on the model (3 cells and a small depth table).
    ops = FakeOps("full")
    record = {"stage": "cells", "cells": []}
    names_ = ["B-c8-aged1-r0", "FT-c8-fresh-r0", "Cm-c8-agedm-r1"]
    stage_cells(ops, record, lambda r: None, 20, names_)
    assert record["ok"] and sorted(record["planned_cells"]) == sorted(names_) and record["mid_depth"] == 20
    assert set(record["templates"]) == {"fresh", "aged1", "agedm"} and record["templates"]["agedm"]["depth"] == 20
    text = "\n".join(summary(record))
    assert "Plumbing" not in text and "| Cm | 8 | agedm | 1/1 |" in text and "r0: autoanalyze" in text
    record["cells"][0].update(scored=False, unscored_because=["because"])
    text = "\n".join(summary(dict(record, stopped="the reason")))
    assert "NOT SCORED B-c8-aged1-r0: ['because']" in text and "STOPPED: the reason" in text
    assert "STOPPED" not in "\n".join(summary(record))
    ops = FakeOps("full")
    record = {"stage": "pilot"}
    stage_pilot(ops, record, lambda r: None)
    assert record["ok"] and record["mid"] == {"depth": 50, "why": "no crossing in 2 to 99"}
    assert sorted(record["fractions"]) == list(range(1, 100))
    assert sorted(record["sizes"]) == list(range(1, 101))
    record.update(agreed="c", cleanup=[])
    assert read_pilot(json.loads(json.dumps(record)), "c") == 50
    assert len(record["targets_sha256"]) == 64
    with_problem, keep_growth = {"stage": "pilot"}, globals()["compare_growth"]
    globals()["compare_growth"] = lambda *a: {"problems": ["x"], "fractions": record["fractions"], "sizes": {}}
    try:
        stage_pilot(FakeOps("full"), with_problem, lambda r: None)
    finally:
        globals()["compare_growth"] = keep_growth
    assert with_problem["ok"] is False and "mid" not in with_problem
    # What the pilot sends and grows.
    assert sum(1 for c in ops.calls if c[0] == "one_write") == 98
    assert sum(1 for c in ops.calls if c[0] == "grow") == 99
    grows = [c[0] for c in ops.calls if c[0] in ("grow", "vacuum") and c[1] == "sql"]
    assert grows == (["grow"] * 10 + ["vacuum"]) * 9 + ["grow"] * 9, grows
    self_test_ownership()
    self_test_depth()
    self_test_tables()
    self_test_command_line()
    print("write_suite self-test: passed")


def refused(call, *errors):
    try:
        call()
    except errors as e:
        return str(e)
    raise AssertionError("not refused")


def foreign(ops, name):
    """Another session's database with one of the stage's names."""
    ops.oids[name], ops.dbs[name] = 77, {"theirs": {"id": "theirs"}}


def kept(ops, name):
    """It is as it was, and nothing was told to its pool or its sessions."""
    return ops.oids.get(name) == 77 and ops.dbs.get(name) == {"theirs": {"id": "theirs"}}


def self_test_ownership():
    def start():
        ops = FakeOps()
        fresh = build_fresh(ops, "tiny")
        return ops, {"fresh": fresh, "aged1": build_aged(ops, "aged1", fresh, 1, "tiny")}
    specs = {c["name"]: c for c in cell_set("tiny")}
    # A cell's name that is taken: at the first cell, and after a cell of this
    # stage whose hold on the name is still there. It survives; no cell follows.
    for first in (True, False):
        ops, templates = start()
        if not first:
            assert run_cell(ops, specs["B-c8-aged1-r0"], templates["aged1"])[0]["teardown"] == [] and "cell" in ops.held
        foreign(ops, "cell")
        touched = []
        for step in ("kill_pool", "drop_now", "creating", "resume_pool"):
            real = getattr(ops, step)
            setattr(ops, step, lambda name, *a, f=real, s=step, **k: touched.append((s, name)) or f(name, *a, **k))
        saved = []
        told = refused(lambda: run_cells(ops, cell_set("tiny"), templates, lambda c: saved.append(c[-1])), SuiteStop)
        assert "not of this stage" in told and "cell still exists" in told and len(saved) == 1, told
        assert "exists already" in saved[0]["problems"][0] and not saved[0]["scored"]
        # The stage's own earlier CREATE of the name may be asked about; nothing else is done.
        assert kept(ops, "cell") and {t for t in touched if t[1] == "cell"} <= {("creating", "cell")}, touched
        told = ops.close()
        assert kept(ops, "cell") and set(ops.oids) == {"cell"} and len(told) == (0 if first else 2), told
        assert not [t for t in touched if t[1] == "cell" and t[0] != "creating"]
    # A scratch name, an aged template's name, the first template's name.
    for name, call in (("sql", lambda ops, t: compare_growth(ops, t["fresh"], 3)),
                       ("real", lambda ops, t: compare_growth(ops, t["fresh"], 3)),
                       ("sql", lambda ops, t: external_frozen(ops, t["fresh"])),
                       ("agedm", lambda ops, t: build_aged(ops, "agedm", t["fresh"], 4, "tiny"))):
        ops, templates = start()
        foreign(ops, name)
        told = refused(lambda: call(ops, templates), SuiteStop)
        assert "exists already" in told and "not of this stage" in told and "still exists" in told, told
        assert kept(ops, name) and name not in ops.held and ops.server is None, name
        assert ops.close() == [] and set(ops.oids) == {name} and kept(ops, name)
    ops = FakeOps()
    foreign(ops, "fresh")
    assert "exists already" in refused(lambda: build_fresh(ops, "tiny"), RuntimeError)
    assert ops.close() == [] and kept(ops, "fresh") and ops.held == set()
    # A CREATE of this stage that outlives its psql, for a cell, a scratch
    # copy and a template: it is ended, or its database is dropped.
    for how in ("ends", "commits"):
        for name, call in (("cell", lambda ops, t: run_cells(ops, cell_set("tiny"), t, lambda c: None)),
                           ("sql", lambda ops, t: compare_growth(ops, t["fresh"], 3)),
                           ("agedm", lambda ops, t: build_aged(ops, "agedm", t["fresh"], 4, "tiny"))):
            ops, templates = start()
            ops.spoil["create"] = (name, how)
            refused(lambda: call(ops, templates), Overrun)
            assert name not in ops.oids and not ops.unfinished and name in ops.held, (how, name)
            assert ops.close() == [] and ops.oids == {}
        ops = FakeOps()
        ops.spoil["create"] = ("fresh", how)  # here the sweep alone does it
        refused(lambda: build_fresh(ops, "tiny"), Overrun)
        assert ops.unfinished and ops.close() == [] and ops.oids == {} and not ops.unfinished


def self_test_depth():
    # One target that is not the first is one entry short, before the aging
    # and after it: the template is not frozen, at the middle depth and at 100.
    def short(name, at, ident="a5"):
        ops = FakeOps()
        fresh = build_fresh(ops, "tiny")
        real, seen = getattr(ops, at), []

        def spoiled(*args):
            if args[0] == name:
                seen.append(1)
                if len(seen) == 1:
                    ops.dbs[name][ident]["history"].pop()
            return real(*args)
        setattr(ops, at, spoiled)
        return ops, fresh
    for name, depth in (("agedm", 23), ("aged100", 100)):
        for at in ("target_rows", "vacuum"):  # vacuum(): after the aging, before the freeze
            ops, fresh = short(name, at)
            told = refused(lambda: build_aged(ops, name, fresh, depth, "tiny"), SuiteStop)
            assert f"1 of 16 targets do not have {depth} history entries: a5 has {depth - 1}" in told, (at, told)
            assert name not in ops.frozen and name not in ops.oids
    ops = FakeOps()
    real_rows = ops.target_rows
    ops.target_rows = lambda name, ids: [dict(x, history=x["history"] * 2) if x["id"] == "a9" else x
                                         for x in real_rows(name, ids)]
    assert "do not have 1 history entries: a9 has 2" in refused(lambda: build_fresh(ops, "tiny"), SuiteStop)
    # The template was whole and the copy is not: the cell is not scored and
    # writes nothing, in a cell that writes the target and in one that does not.
    for name in ("C1-c8-fresh-r0", "A1-c8-aged1-r0", "FT-c8-fresh-r0"):
        ops = FakeOps()
        fresh = build_fresh(ops, "tiny")
        templates = {"fresh": fresh, "aged1": build_aged(ops, "aged1", fresh, 1, "tiny")}
        spec = [c for c in cell_set("tiny") if c["name"] == name][0]
        ops.calls = []
        ops.spoil["db"] = [(1, lambda rows: rows["a5"]["history"].append(dict(rows["a5"]["history"][0])))]
        cell, _ = run_cell(ops, spec, templates[spec["template"]])
        assert any("do not have 1 history entries: a5 has 2" in m for m in cell["problems"]), cell["problems"]
        assert not cell["scored"] and not [c for c in ops.calls if c[0] in ("run_writers", "warm_reads")]
    # The fraction of a depth that the targets do not have is no fraction.
    for k, at in ((1, 0), (2, 1), (3, 2)):  # before any growth, and after each statement
        ops = FakeOps()
        fresh = build_fresh(ops, "tiny")
        real_external, calls = ops.external, []

        def one_short(targets, name):
            calls.append(1)
            if len(calls) == k:
                ops.dbs[name]["a5"]["history"].pop()
            return real_external(targets, name)
        ops.external = one_short
        told = refused(lambda: compare_growth(ops, fresh, 3), ValueError)
        assert f"the targets have {k - 1} to {k} history entries, {k} expected" in told, told
        assert at + 1 == k and "sql" not in ops.oids
    ops = FakeOps()
    fresh = build_fresh(ops, "tiny")
    real_external = ops.external
    seen = []
    ops.external = lambda targets, name: seen.append(1) or dict(
        real_external(targets, name), **({"depth": {"min": 4, "max": 5}} if len(seen) == 4 else {}))
    assert "4 to 5" in refused(lambda: compare_growth(ops, fresh, 3, 5), ValueError)  # also_size
    for change, words in (({"rows": 15}, "15 of 16 targets"), ({"depth": {"min": 1, "max": 2}}, "1 to 2"),
                          ({"depth": {"min": 2, "max": 2}}, "2 to 2"), ({"depth": {"min": 0, "max": 1}}, "0 to 1")):
        ops = FakeOps()
        fresh = build_fresh(ops, "tiny")
        ops.external = lambda targets, name, f=ops.external: dict(f(targets, name), **change)
        assert words in refused(lambda: external_frozen(ops, fresh), ValueError), change


def self_test_tables():
    def rep(n, **change):
        flags, before = change.pop("flags", []), change.pop("observed_before", [])
        eligible = change.pop("eligible", [])
        c = full_cell(**{"fpi__images": 400 * (n + 1), **change})
        c.update(rep=n, template="aged1", name=f"C1-c8-aged1-r{n}", flags=flags,
                 timing={"per_s": 100.0 + n, "p50_ms": 1.0, "p99_ms": 2.0}, scored=True,
                 maintenance={"before": {"observed": before}, "measured": {"estimated_eligible": eligible}})
        c["figures"] = figures(c)
        return c

    def table(*cells):
        return "\n".join(summary({"stage": "cells", "cells": list(cells)}))
    whole = table(rep(0), rep(1), rep(2))
    assert "| 3/3 |" in whole and "| 0.100 / 0.200 / 0.300 (3 of 3) | - |" in whole and "WITHHELD" not in whole
    assert "r0" not in whole and "first write per target after read preparation" in whole
    no = {"complete": False, "withheld": "the end 0/9 is not on disk yet (False)"}
    part = table(rep(0, fpi=no), rep(1), rep(2, fpi=no))
    assert "| 3/3 |" in part and "| 0.200 / 0.200 / 0.200 (1 of 3; withheld: r0, r2) | - |" in part, part
    assert "PAGE IMAGES WITHHELD C1-c8-aged1-r0: the end 0/9" in part and "WITHHELD C1-c8-aged1-r1" not in part
    none = table(rep(0, fpi=no), rep(1, fpi=None), rep(2, fpi=no))
    assert "| - (0 of 3; withheld: r0, r1, r2) |" in none and "WITHHELD C1-c8-aged1-r1: None" in none
    # An unscored repetition is neither valid nor withheld: it is not in the denominator.
    bad = rep(1)
    bad.update(scored=False, unscored_because=["x"])
    two = table(rep(0, fpi=no), bad, rep(2))
    assert "| 2/3 |" in two and "(1 of 2; withheld: r0)" in two and "NOT SCORED C1-c8-aged1-r1" in two
    assert covered([], "fpi_per_write") == "-" == covered([], "alerts_hot_share")
    other = [rep(0), rep(1)]
    del other[1]["figures"]["alerts_hot_share"]
    assert covered(other, "alerts_hot_share") == "0.750 / 0.750 / 0.750 (1 of 2; withheld: r1)"
    # Maintenance: what was observed, by repetition and with each one's values, and the estimate apart from it.
    seen = table(rep(0), rep(1, flags=["autoanalyze"], eligible=["autoanalyze"], fpi=no), rep(2))
    assert "| r1: autoanalyze |" in seen and "a group in which" not in whole
    assert "*eligible* is an estimate" in seen and "| observed, measured |" in seen
    lines = [m for m in seen.split("\n") if m.startswith("| C1 | 8 | aged1 | r")]
    assert len(lines) == 3 and lines[0].endswith("| 0.100 | - | - | - |"), lines
    assert lines[1].endswith("| withheld | autoanalyze | - | autoanalyze |") and "| 101.000 |" in lines[1]
    before = table(rep(0, observed_before=["autovacuum"]), rep(1))
    lines = [m for m in before.split("\n") if m.startswith("| C1 | 8 | aged1 | r")]
    assert len(lines) == 2 and lines[0].endswith("| - | autovacuum | - |") and lines[1].endswith("| - | - | - |")
    # Eligible alone is no flag and no reason for the second table.
    assert "Each repetition" not in table(rep(0, eligible=["autoanalyze"]))


def self_test_command_line():
    """main() with a model in place of write_ops: what reaches the stage, and
    what is refused before it does."""
    import tempfile
    made = []

    class Live:
        head, changed = "abc", ""

        @classmethod
        def checkout(cls):
            return cls.head, cls.changed

        @staticmethod
        def LiveOps(out, profile, rows):
            made.append(FakeOps(profile))
            assert Path(out).is_dir() and rows == ROWS[profile]
            return made[-1]

        @staticmethod
        def kill_children():
            return []

        @staticmethod
        def kill_and_exit():
            raise AssertionError("the cleanup did not end")
    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        pilot = folder / "pilot" / "pilot.json"

        def run(name, *args, agreed="abc"):
            made.clear()
            status = main([str(folder / name), "--agreed", agreed, *args], Live)
            assert len(made) == 1 and made[0].swept == [] and made[0].oids == {}
            return status, json.loads((folder / name / "results.json").read_text())

        def no(name, *args, agreed="abc"):
            made.clear()
            told = refused(lambda: main([str(folder / name), "--agreed", agreed, *args], Live), SystemExit)
            assert not made and not (folder / name).exists(), args
            return told
        status, got = run("check", "--stage", "check")
        assert status == 0 and got["ok"] and got["seed_requests"] == SEED_POSTS and len(got["cells"]) == 5
        assert len(got["targets_sha256"]) == 64 and sum(got["requests"].values()) == 242
        assert not (folder / "check" / "pilot.json").exists() and "pilot_sha256" not in got
        # The round: the pilot's own file, as its stage wrote it, is the cells stage's input.
        status, got = run("pilot", "--stage", "pilot")
        assert status == 0 and got["mid"]["depth"] == 50 and json.loads(pilot.read_text())["cleanup"] == []
        name = "Cm-c8-agedm-r1"
        status, got = run("cells", "--stage", "cells", "--pilot", str(pilot), "--cells", name)
        assert status == 0 and got["ok"] and got["planned_cells"] == [name] and got["mid_depth"] == 50
        assert got["pilot_sha256"] == hashlib.sha256(pilot.read_bytes()).hexdigest()
        assert {k: v["depth"] for k, v in got["templates"].items()} == {"fresh": 1, "agedm": 50}
        assert len({v["targets_sha256"] for v in got["templates"].values()}) == 1
        assert name.split("-")[0] + " | 8 | agedm | 1/1" in (folder / "cells" / "summary.md").read_text()
        # Another commit's pilot, also when this run is of the checked-out one.
        told = no("x1", "--stage", "cells", "--pilot", str(pilot), agreed="abd")
        assert "the pilot is of 'abc' and this run of 'abd'" in told
        Live.head = "abd"
        assert "the pilot is of" in no("x2", "--stage", "cells", "--pilot", str(pilot), agreed="abd")
        assert "is not the agreed one" in no("x3", "--stage", "cells", "--pilot", str(pilot))
        Live.head, Live.changed = "abc", " M scripts/bench/write_ops.py"
        assert "not the commit" in no("x4", "--stage", "check")
        Live.changed = ""
        assert "is not the agreed one" in no("x5", "--stage", "check", agreed="abd")
        (folder / "half.json").write_text(json.dumps(dict(json.loads(pilot.read_text()), ok=False)))
        assert "complete pilot" in no("x6", "--stage", "cells", "--pilot", str(folder / "half.json"))
        for args in (("--stage", "cells"), ("--stage", "pilot", "--pilot", str(pilot)),
                     ("--stage", "check", "--cells", name), ("--stage", "check", "--cells", "")):
            assert "--pilot goes with stage cells" in no("x7", *args), args
        for cells in ("", "X", f"{name},{name}"):
            assert "no such cell" in no("x8", "--stage", "cells", "--pilot", str(pilot), "--cells", cells), cells
        # Without a stand-in the live half is write_ops itself, asked under that name.
        before = sys.modules.get("write_ops")
        sys.modules["write_ops"] = Live
        try:
            made.clear()
            assert main([str(folder / "own"), "--stage", "check", "--agreed", "abc"]) == 0 and len(made) == 1
        finally:
            del sys.modules["write_ops"]
            if before is not None:
                sys.modules["write_ops"] = before
        # An output folder that is there already is not used again.
        refused(lambda: main([str(folder / "check"), "--agreed", "abc", "--stage", "check"], Live), FileExistsError)
        # A stage that fails says so in its status and in its record, and is swept.
        real = Live.LiveOps

        def failing(out, profile, rows):
            ops = real(out, profile, rows)
            ops.fail = ("checkpoint", 1)
            return ops
        Live.LiveOps = staticmethod(failing)
        status, got = run("failed", "--stage", "check")
        assert status == 1 and got["ok"] is False and any("checkpoint failed" in m for m in got["cells"][0]["problems"])
    # The seed's own requests are bench_compare's constant.
    source = (Path(__file__).resolve().parent / "bench_compare.py").read_text()
    assert f"\nSEED_ALERTS = {SEED_POSTS}\n" in source and "for i in range(SEED_ALERTS):" in source


class FakeFail:
    """run_cells() with one cell's outcome given (the stop rule alone)."""

    def __init__(self, ops, cell, overrun):
        self.ops, self.cell, self.overrun = ops, cell, overrun

    def __getattr__(self, name):
        if name in ("kill_writers", "stop_server"):
            return lambda: None
        if name in ("hold", "wait_empty", "drop"):
            return lambda db: None
        if name == "gone":
            return lambda db: "given: " + str(self.cell["teardown"])
        return getattr(self.ops, name)


def main(argv=None, live=None):
    """`live`: what stands in for write_ops (the self-test's model)."""
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--self-test"]:
        self_test()
        return 0
    p = argparse.ArgumentParser(description="write case W1", allow_abbrev=False)
    p.add_argument("out")
    p.add_argument("--stage", required=True, choices=sorted(STAGE_LIMITS))
    p.add_argument("--agreed", required=True, help="the full commit that was agreed for this run")
    p.add_argument("--pilot", help="stage cells: the pilot's pilot.json")
    p.add_argument("--cells", help="stage cells: names, comma-separated (default: all 30)")
    a = p.parse_args(argv)
    if (a.stage == "cells") != bool(a.pilot) or (a.cells is not None and a.stage != "cells"):
        raise SystemExit("--pilot goes with stage cells, and only there; so does --cells")
    mid, pilot = None, Path(a.pilot).read_bytes() if a.pilot else b""
    if a.pilot:
        mid = read_pilot(json.loads(pilot), a.agreed)
    names = a.cells.split(",") if a.cells is not None else None
    if names is not None:
        chosen(cell_set("full"), names)
    if live is None:
        import write_ops as live  # the only part that touches a server
    check_agreed(a.agreed, *live.checkout())
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=False)
    profile = "tiny" if a.stage == "check" else "full"
    record = {"stage": a.stage, "agreed": a.agreed, "profile": profile, "cells": [], "ok": False}
    if a.pilot:
        record["pilot_sha256"] = hashlib.sha256(pilot).hexdigest()

    def save(r):
        (out / "results.json").write_text(json.dumps(r, indent=1, default=str))

    def work(ops):
        if a.stage == "check":
            stage_check(ops, record, save)
        elif a.stage == "pilot":
            stage_pilot(ops, record, save)
        else:
            stage_cells(ops, record, save, mid, names)
    status = run_stage(live, out, profile, record, work, STAGE_LIMITS[a.stage])
    save(record)
    if a.stage == "pilot":
        (out / "pilot.json").write_text(json.dumps(record, indent=1, default=str))
    (out / "summary.md").write_text("\n".join(summary(record)) + "\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
