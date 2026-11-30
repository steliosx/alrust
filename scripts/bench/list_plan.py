"""Stage A of the alert list, part of the pgtune suite: plan probes only.

Question: would an index on alerts.last_receive_time make Alerta's list
query faster, and is the page a large enough part of the list's SQL to be
worth an arm? No load, no Alerta server, no new arm: EXPLAIN (ANALYZE,
BUFFERS, FORMAT JSON) of transcribed statements on two throwaway copies of
the pgtune template. The result is a screen. It says nothing about the
time of a request.

Statements, transcribed from Alerta 9.1.0 (f4312727: views/alerts.py,
database/backends/postgres/base.py and utils.py) and the web UI
(2687e4af), not captured from a server. Alerta's datetime adapter
(base.py:86, 125-127) sends a quoted ISO text with milliseconds and 'Z' and
no cast, so the cutoff here is the same untyped literal, taken once:
  benchmark URL  GET /alerts?page-size=50&sort-by=lastReceiveTime
  UI default     GET /alerts?status=open&status=ack&sort-by=severity
                 &sort-by=lastReceiveTime&page=1&page-size=20
  environments   GET /environments?status=open&status=ack, which the UI
                 requests at the same time as its list (Alerts.vue,
                 refreshAlerts): no time filter, LIMIT 50 on the names and
                 LIMIT 1000 on the CUBE totals, as _fetchall appends. The
                 fixture has one environment, so no statement about a site
                 with many follows.

Sequences, each in the server's order in one session, never mixed:
  bench-onecount  G1, P1      the benchmark URL with the add-on's onecount
  bench-stock     S1a, S1b, P1
  ui-onecount     G2, P2
  ui-stock        S2a, S2b, P2
  environments    E1, E2, E3  reported alone: the UI requests it concurrently

Copies. The template has VACUUM (ANALYZE) (seed()); both copies are made
from it and neither is analyzed again, so both have the same statistics.
The proof is recorded: a digest of pg_stats for alerts, and reltuples and
relpages, for both. Copy B has FAST_INDEX; copy I has it and an index on
(last_receive_time DESC). Each repeat runs every sequence on both copies,
and which copy is first alternates from repeat to repeat; one repeat is
run before them, on both, and discarded.

Screen and gate, on the bench-onecount sequence (the UI and stock tables
have no gate): the page's share of page plus grouped count, medians, on
copy B, is at least 25%; then the median of the sum is lower on copy I and
every one of the five pairs is a win for I. The gate is evaluated only at
100,000 alerts, and it covers the SQL of the benchmark URL: it does not
propose an arm. An arm needs its own write evidence (many identities,
changing values) and Codex's agreement. Five pairs and one runner are a
screen, not a result. An EXPLAIN Execution
Time is the server's own, without the client and without the network.

Correctness, untimed, on both copies: the row count, the cutoff later than
every last_receive_time, the counts and the environments the same rows, and
the pages the same complete rows. Rows with an equal sort key at the end of
a page may be chosen differently (the statements have no tie-breaker); the
page is then compared as: all rows above the boundary key complete and
equal, and the right number of distinct, qualifying rows with the key of
the boundary, each equal to its row in the table.

The earlier evidence for the cost of this index to writes is Codex's
12,000-row SQL result of 20 November (heap-only updates 44 of 48 to 0 of
48, cluster WAL 100,272 to 129,384 bytes): another fixture, quoted with it
and not a result of this step. Any proposal of an arm needs its own write
evidence with many identities and changing values.
"""

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

# `python3 -I` leaves the script's directory off the path.
sys.path.insert(0, str(Path(__file__).resolve().parent))

REPEATS = 5
GATE_ROWS = 100000
WARM = 1
SHARE_MIN = 0.25
LIST_DBS = {"B": "bench_pgtune_list_b", "I": "bench_pgtune_list_i"}  # B: FAST_INDEX; I: and the index under test
TEST_INDEX = "CREATE INDEX alerts_list_newest ON alerts (last_receive_time DESC)"
SEQUENCES = {"bench-onecount": ("G1", "P1"), "bench-stock": ("S1a", "S1b", "P1"),
             "ui-onecount": ("G2", "P2"), "ui-stock": ("S2a", "S2b", "P2"),
             "environments": ("E1", "E2", "E3")}
# Alerta 9.1.0's get_alerts() without history and raw data (its own text).
COLUMNS = ('id, resource, event, environment, severity, correlate, status, service, "group", value, "text",'
           'tags, attributes, origin, type, create_time, timeout, NULL as raw_data, customer, duplicate_count, repeat,'
           'previous_severity, trend_indication, receive_time, last_receive_id, last_receive_time, update_time,'
           'array[]::history[] as history')
SEVERITIES = {"security": 0, "critical": 1, "major": 2, "minor": 3, "warning": 4, "indeterminate": 5,
              "informational": 6, "normal": 7, "ok": 7, "cleared": 7, "debug": 8, "trace": 9, "unknown": 10}


def cutoff(now):
    """Alerta's text of a query time: milliseconds, cut, and 'Z'."""
    return now.strftime("%Y-%m-%dT%H:%M:%S") + f".{now.microsecond // 1000:03}Z"


def statements(c, environments):
    """Every transcribed statement by name. `c` is the cutoff's text."""
    join = "JOIN (VALUES {}) AS s(sev, code) ON alerts.severity = s.sev ".format(
        ", ".join(f"('{name}', {code})" for name, code in SEVERITIES.items()))
    bench = f"1=1\nAND last_receive_time <= '{c}'"
    ui = f"{bench}\nAND \"status\"=ANY(ARRAY['open', 'ack'])"
    env_where = "1=1\nAND \"status\"=ANY(ARRAY['open', 'ack'])"
    env_filter = "AND environment in ({})".format(", ".join(f"'{e}'" for e in environments)) if environments else ""

    def page(where, sort, joins, limit):
        return f"SELECT {COLUMNS} FROM alerts {joins} WHERE {where} ORDER BY {sort} LIMIT {limit} OFFSET 0"

    def counts(where, n):
        return {f"G{n}": f"SELECT severity, status, COUNT(*) FROM alerts WHERE {where} GROUP BY severity, status",
                f"S{n}a": f"SELECT severity, COUNT(*) FROM alerts WHERE {where} GROUP BY severity",
                f"S{n}b": f"SELECT status, COUNT(*) FROM alerts WHERE {where} GROUP BY status"}

    return {**counts(bench, 1), "P1": page(bench, "last_receive_time DESC", "", 50),
            **counts(ui, 2), "P2": page(ui, "s.code ASC,last_receive_time DESC", join, 20),
            "E1": f"SELECT COUNT(DISTINCT environment) FROM alerts WHERE {env_where}",
            "E2": "SELECT DISTINCT environment FROM alerts order by environment ASC LIMIT 50 OFFSET 0",
            "E3": f"SELECT environment, severity, status, count(1) FROM alerts WHERE {env_where} {env_filter} "
                  "GROUP BY environment, CUBE(severity, status) LIMIT 1000 OFFSET 0"}


def parse_many(text):
    """The JSON arrays of several EXPLAIN statements, one after another."""
    decoder, out, i = json.JSONDecoder(), [], 0
    while text[i:].strip():
        i += len(text[i:]) - len(text[i:].lstrip())
        value, i = decoder.raw_decode(text, i)
        out.append(value)
    return out


def describe(explained):
    """One EXPLAIN result, the parts that are kept."""
    top = explained["Plan"]
    nodes, todo = [], [top]
    while todo:
        node = todo.pop(0)
        nodes.append({"node": node["Node Type"], "relation": node.get("Relation Name"),
                      "index": node.get("Index Name"), "index_cond": node.get("Index Cond"),
                      "filter": node.get("Filter"), "rows": node.get("Actual Rows"),
                      "workers_planned": node.get("Workers Planned"), "workers_launched": node.get("Workers Launched")})
        todo += node.get("Plans", [])
    return {"execution_ms": explained["Execution Time"], "planning_ms": explained["Planning Time"],
            "shared_hit": top.get("Shared Hit Blocks"), "shared_read": top.get("Shared Read Blocks"),
            "jit": explained.get("JIT"), "nodes": nodes}


def run_sequence(bc, db, names, texts):
    """One session: the sequence's statements in order, each EXPLAINed."""
    out = bc.psql(db, ";\n".join(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {texts[n]}" for n in names))
    plans = [describe(value[0]) for value in parse_many(out)]
    if len(plans) != len(names):
        raise RuntimeError(f"{db}: {len(plans)} plans for {names}")
    return dict(zip(names, plans))


def run_probes(bc, texts):
    """Every sequence on both copies; the first repeat is the warm-up."""
    out = {"order": [], "runs": {name: {"B": [], "I": []} for name in SEQUENCES}}
    for rep in range(-WARM, REPEATS):
        arms = ["B", "I"] if rep % 2 == 0 else ["I", "B"]
        out["order"].append({"repeat": rep, "first": arms[0], "measured": rep >= 0})
        for seq, names in SEQUENCES.items():
            for arm in arms:
                plans = run_sequence(bc, LIST_DBS[arm], names, texts)
                if rep >= 0:
                    out["runs"][seq][arm].append(plans)
    return out


def median(values):
    ordered, n = sorted(values), len(values)
    return ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2


def spread(values):
    return {"values": [round(v, 3) for v in values], "median": round(median(values), 3),
            "min": round(min(values), 3), "max": round(max(values), 3)}


def sums(runs):
    """Per repeat, the execution time of the whole sequence."""
    return [sum(p["execution_ms"] for p in run.values()) for run in runs]


def part(runs, name):
    return [run[name]["execution_ms"] for run in runs]


def page_share(runs, seq, arm):
    """The page's share of one sequence's SQL (pure), the one estimator of
    the gate, the table and the summary: median page / (median page + the
    sum of the medians of the sequence's counts). The counts are G1 for
    onecount and S1a, S1b for stock."""
    of = runs[seq][arm]
    page_ms = median(part(of, "P1"))
    counts_ms = sum(median(part(of, n)) for n in SEQUENCES[seq] if n != "P1")
    total = page_ms + counts_ms
    return {"page_ms": round(page_ms, 3), "counts": [n for n in SEQUENCES[seq] if n != "P1"],
            "denominator_ms": round(total, 3), "share": page_ms / total if total else None}


def gate(runs, rows):
    """The bench-onecount sequence's screen and gate (pure). `passed` is None
    where the fixture is not the 100,000-row one: nothing is evaluated."""
    b, i = runs["bench-onecount"]["B"], runs["bench-onecount"]["I"]
    measured = page_share(runs, "bench-onecount", "B")
    share = measured["share"]
    total_b, total_i = sums(b), sums(i)
    wins = sum(x < y for x, y in zip(total_i, total_b))
    screen_ok = share is not None and share >= SHARE_MIN
    improved = median(total_i) < median(total_b) and wins == len(total_b)
    return {"page_share": share, "page_share_detail": measured, "page_share_min": SHARE_MIN, "screen_passed": screen_ok,
            "total_ms": {"B": spread(total_b), "I": spread(total_i)}, "wins": wins, "pairs": len(total_b),
            "improved": improved, "rows": rows, "evaluated": rows == GATE_ROWS,
            "passed": bool(screen_ok and improved) if rows == GATE_ROWS else None}


def table(runs):
    """Per sequence, arm and statement: the spread; with the sequence's sum."""
    out = {}
    for seq, names in SEQUENCES.items():
        out[seq] = {}
        for arm in ("B", "I"):
            out[seq][arm] = {**{n: {**spread(part(runs[seq][arm], n)), "shared_hit": spread(
                                        [r[n]["shared_hit"] for r in runs[seq][arm]]), "shared_read": spread(
                                        [r[n]["shared_read"] for r in runs[seq][arm]])} for n in names},
                             "sum": spread(sums(runs[seq][arm]))}
    # The stock list is the page with two counts, the onecount list with one.
    for key, seq in (("bench", "bench-onecount"), ("stock", "bench-stock")):
        out[f"{key}_page_share"] = {arm: page_share(runs, seq, arm) for arm in ("B", "I")}
    return out


# ----------------------------------------------------------- correctness

def page_key(row, ui):
    """The sort key of a page row."""
    return (SEVERITIES[row["severity"]], row["last_receive_time"]) if ui else (row["last_receive_time"],)


def ordered(keys, ui):
    """Is a list of page keys in the statement's order? (pure)"""
    # s.code ascending and time descending, or time descending.
    for a, b in zip(keys, keys[1:]):
        if ui:
            if a[0] > b[0] or (a[0] == b[0] and a[1] < b[1]):
                return False
        elif a[0] < b[0]:
            return False
    return True


def compare_pages(page_b, page_i, boundary_rows, above_total, limit, ui):
    """The problems of the two pages (pure). `boundary_rows`: every row of
    the table with the boundary's key (complete), `above_total`: how many
    rows have a key before it."""
    problems = []
    for name, page in (("B", page_b), ("I", page_i)):
        ids = [r["id"] for r in page]
        if len(page) != limit or len(set(ids)) != limit:
            problems.append(f"copy {name}: {len(page)} rows, {len(set(ids))} distinct ids")
            return problems
        if not ordered([page_key(r, ui) for r in page], ui):
            problems.append(f"copy {name}: the page is not in the sort order")
    boundary = page_key(page_b[-1], ui)
    in_table = {r["id"]: r for r in boundary_rows}
    above = {}
    for name, page in (("B", page_b), ("I", page_i)):
        if page_key(page[-1], ui) != boundary:
            problems.append(f"copy {name}: the last row has another key than copy B's")
            continue
        mine = {r["id"]: r for r in page if page_key(r, ui) != boundary}
        if len(mine) != above_total:
            problems.append(f"copy {name}: {len(mine)} rows above the boundary, {above_total} in the table")
        edge = [r for r in page if page_key(r, ui) == boundary]
        if len(mine) + len(edge) != limit or len(edge) > len(in_table):
            problems.append(f"copy {name}: {len(edge)} rows at the boundary")
        for row in edge:
            if row != in_table.get(row["id"]):
                problems.append(f"copy {name}: a boundary row is not the table's row")
        above[name] = mine
    if len(above) == 2 and above["B"] != above["I"]:
        problems.append("the rows above the boundary differ between the copies")
    return problems


def rows_sql(text):
    return f"SELECT COALESCE(json_agg(row_to_json(t)), '[]') FROM ({text}) t"


def boundary_sql(page_text, row, ui):
    """(the rows with the boundary's key, how many have a key before it);
    the statement's own FROM and WHERE, so that only qualifying rows count."""
    middle = page_text[page_text.index(" FROM alerts"):page_text.index(" ORDER BY ")]
    time = f"'{row['last_receive_time']}'::timestamp"
    if ui:
        code = SEVERITIES[row["severity"]]
        same, before = (f"s.code = {code} AND last_receive_time = {time}",
                        f"(s.code < {code} OR (s.code = {code} AND last_receive_time > {time}))")
    else:
        same, before = f"last_receive_time = {time}", f"last_receive_time > {time}"
    return (rows_sql(f"SELECT {COLUMNS}{middle} AND {same}"),
            f"SELECT count(*){middle} AND {before}")


def check_copies(bc, texts, c, environments, wanted):
    """Untimed: the two copies give the same answers (problems, facts)."""
    problems, facts = [], {"environments": environments, "cutoff": c}
    for arm, db in LIST_DBS.items():
        count = int(bc.psql(db, "SELECT count(*) FROM alerts"))
        late = int(bc.psql(db, f"SELECT count(*) FROM alerts WHERE last_receive_time > '{c}'"))
        facts[f"rows_{arm}"] = count
        if count != wanted:
            problems.append(f"copy {arm}: {count} rows, {wanted} wanted")
        if late:
            problems.append(f"copy {arm}: {late} rows are later than the cutoff")
    for name in ("G1", "S1a", "S1b", "G2", "S2a", "S2b", "E1", "E2", "E3"):
        got = {arm: bc.sql_json(db, f"SELECT COALESCE(json_agg(row_to_json(t) ORDER BY row_to_json(t)::text), '[]') "
                                    f"FROM ({texts[name]}) t") for arm, db in LIST_DBS.items()}
        if got["B"] != got["I"] or not got["B"]:
            problems.append(f"{name}: the copies differ or are empty")
        facts[f"rows_of_{name}"] = len(got["B"])
    for name, ui, limit in (("P1", False, 50), ("P2", True, 20)):
        pages = {arm: bc.sql_json(db, rows_sql(texts[name])) for arm, db in LIST_DBS.items()}
        same_sql, before_sql = boundary_sql(texts[name], pages["B"][-1], ui)
        boundary_rows = bc.sql_json(LIST_DBS["B"], same_sql)
        above = int(bc.psql(LIST_DBS["B"], before_sql))
        problems += [f"{name}: {p}" for p in
                     compare_pages(pages["B"], pages["I"], boundary_rows, above, limit, ui)]
        edge = [r for r in pages["B"] if page_key(r, ui) == page_key(pages["B"][-1], ui)]
        facts[f"{name}_rows"] = limit
        facts[f"{name}_distinct_keys"] = len({page_key(r, ui) for r in pages["B"]})
        facts[f"{name}_boundary_group"] = len(boundary_rows)
        facts[f"{name}_tie_straddles"] = len(boundary_rows) > len(edge)
    return problems, facts


def stats_digest(bc, db):
    """The statistics that the planner has for alerts: equal in both copies."""
    stats = bc.psql(db, "SELECT s::text FROM pg_stats s WHERE schemaname = 'public' "
                        "AND tablename = 'alerts' ORDER BY attname")
    sizes = bc.sql_json(db, "SELECT json_build_object('reltuples', reltuples, 'relpages', relpages, "
                            "'relallvisible', relallvisible) FROM pg_class WHERE oid = 'alerts'::regclass")
    return {"pg_stats_sha256": hashlib.sha256(stats.encode()).hexdigest(),
            "columns": len(stats.splitlines()), **sizes}


def index_sizes(bc, db):
    return bc.sql_json(db, "SELECT json_object_agg(indexrelname, pg_relation_size(indexrelid)) "
                           "FROM pg_stat_user_indexes WHERE relname = 'alerts'")


def prepare(bc, record):
    """The Stage A record, before pgbouncer starts (called by pgtune_suite).
    A failure is recorded and fails the run at its end; the rest goes on."""
    rec = {"repeats": REPEATS, "warm_repeats": WARM, "index": TEST_INDEX, "problems": []}
    record["pgtune"]["list"] = rec
    try:
        fill(bc, record, rec)
    except Exception as e:  # a partial run still keeps results.json
        rec["problems"].append(f"stage A stopped: {e!r}")


def fill(bc, record, rec):
    for arm, db in LIST_DBS.items():
        bc.psql(db, bc.FAST_INDEX)
        if arm == "I":
            bc.psql(db, TEST_INDEX)
    c = cutoff(datetime.now(timezone.utc))
    environments = bc.psql(LIST_DBS["B"], "SELECT DISTINCT environment FROM alerts ORDER BY 1 LIMIT 50")
    environments = environments.split("\n") if environments else []
    texts = statements(c, environments)
    rec["cutoff"], rec["statements"] = c, texts
    rec["statistics"] = {arm: stats_digest(bc, db) for arm, db in LIST_DBS.items()}
    rec["statistics_equal"] = rec["statistics"]["B"] == rec["statistics"]["I"]
    rec["settings"] = {name: bc.psql("postgres", f"SHOW {name}") for name in
                       ("max_parallel_workers_per_gather", "random_page_cost", "work_mem", "shared_buffers", "jit")}
    problems, rec["facts"] = check_copies(bc, texts, c, environments, record["pgtune"]["rows"])
    if not rec["statistics_equal"]:
        problems.append("the copies' statistics differ")
    rec["problems"] += problems
    probes = run_probes(bc, texts)
    rec["order"], rec["runs"] = probes["order"], probes["runs"]
    rec["index_sizes"] = {arm: index_sizes(bc, db) for arm, db in LIST_DBS.items()}
    rec["table"] = table(probes["runs"])
    rec["gate"] = gate(probes["runs"], record["pgtune"]["rows"])
    # Only a valid record may pass.
    if problems:
        rec["gate"]["passed"] = False


def summary(record):
    rec = record["pgtune"]["list"]
    if "gate" not in rec:
        return ["", "## Stage A of the alert list: no result", "", f"Problems: {'; '.join(rec['problems'])}"]
    lines = ["", "## Stage A of the alert list: plan probes only", "",
             f"{rec['gate']['rows']} alerts. Transcribed statements, two throwaway copies, {rec['repeats']} repeats after one discarded, "
             f"EXPLAIN Execution Time (server-side ms). Cutoff {rec['cutoff']}. One environment in the fixture. "
             "Not a request time, not a capacity claim. Codex's 12,000-row result of 20 Nov (heap-only updates 44 of "
             "48 to 0 of 48 with this index) is other evidence, on another fixture.", "",
             f"Statistics equal in both copies: {rec['statistics_equal']}. Problems: "
             f"{'; '.join(rec['problems']) or 'none'}.", "",
             "| sequence | statement | copy B ms (min to max) | copy I ms (min to max) |", "|---|---|---|---|"]
    for seq in SEQUENCES:
        for name in (*SEQUENCES[seq], "sum"):
            cells = []
            for arm in ("B", "I"):
                s = rec["table"][seq][arm][name]
                cells.append(f"{s['median']:.2f} ({s['min']:.2f} to {s['max']:.2f})")
            lines.append(f"| {seq} | {name} | {cells[0]} | {cells[1]} |")
    g = rec["gate"]
    lines += ["", f"Page share of the onecount list on copy B: {g['page_share']:.1%} (screen: at least "
                  f"{g['page_share_min']:.0%}; passed: {g['screen_passed']}). Pairs won by the index copy: {g['wins']} "
                  f"of {g['pairs']}; median sum lower: {g['total_ms']['I']['median'] < g['total_ms']['B']['median']}. "
                  f"Gate: {'passed' if g['passed'] else 'not evaluated (other row count)' if g['passed'] is None else 'not passed'}; "
                  "it covers the benchmark URL's SQL only. No arm follows from it: an arm needs its own write evidence "
                  "(many identities, changing values) and Codex's agreement. "
                  "Stock list page share, copy B: "
                  f"{rec['table']['stock_page_share']['B']['share']:.1%} (denominator: page plus S1a plus S1b medians).", "",
              "Tie at the page end: " + "; ".join(
                  f"{name}: {rec['facts'][name + '_boundary_group']} rows share the boundary key, straddles the end: "
                  f"{rec['facts'][name + '_tie_straddles']}" for name in ("P1", "P2")) + "."]
    return lines


# ------------------------------------------------------------- self-test

def self_test():
    c = cutoff(datetime(2026, 11, 29, 18, 5, 4, 987654, tzinfo=timezone.utc))
    assert c == "2026-11-29T18:05:04.987Z"
    texts = statements(c, ["Production"])
    assert set(texts) >= {n for names in SEQUENCES.values() for n in names}
    assert "'2026-11-29T18:05:04.987Z'" in texts["P1"] and "timestamptz" not in " ".join(texts.values())
    assert texts["P1"].endswith("ORDER BY last_receive_time DESC LIMIT 50 OFFSET 0") and "JOIN" not in texts["P1"]
    assert "s.code ASC,last_receive_time DESC LIMIT 20 OFFSET 0" in texts["P2"] and "JOIN (VALUES" in texts["P2"]
    assert texts["P2"].count("last_receive_time <=") == 1 and "ANY(ARRAY['open', 'ack'])" in texts["P2"]
    assert "last_receive_time" not in texts["E1"] + texts["E2"] + texts["E3"]  # no time filter
    assert "environment in ('Production')" in texts["E3"] and texts["E3"].endswith("LIMIT 1000 OFFSET 0")
    assert "environment in" not in statements(c, [])["E3"]
    assert COLUMNS.count(",") == 27
    assert parse_many('[{"a": 1}]\n[{"b": 2}]') == [[{"a": 1}], [{"b": 2}]] and parse_many("") == []
    plan = {"Plan": {"Node Type": "Limit", "Actual Rows": 50, "Shared Hit Blocks": 7,
                     "Plans": [{"Node Type": "Index Scan", "Relation Name": "alerts", "Index Name": "x",
                                "Index Cond": "(a <= b)"}]}, "Execution Time": 3.5, "Planning Time": 0.2}
    d = describe(plan)
    assert d["execution_ms"] == 3.5 and d["nodes"][1]["index"] == "x" and d["shared_hit"] == 7 and d["jit"] is None

    # The gate: share, medians and every pair.
    def runs(pages_b, counts_b, pages_i, counts_i):
        def one(ps, cs):
            return [{"G1": {"execution_ms": c_, "shared_hit": 1, "shared_read": 0}, "P1": {"execution_ms": p, "shared_hit": 1, "shared_read": 0}} for p, c_ in zip(ps, cs)]
        return {"bench-onecount": {"B": one(pages_b, counts_b), "I": one(pages_i, counts_i)}}
    five = [10.0] * 5
    g = gate(runs([30.0] * 5, five, [20.0] * 5, five), GATE_ROWS)
    assert g["page_share"] == 0.75 and g["screen_passed"] and g["wins"] == 5 and g["passed"]
    g = gate(runs([30.0] * 5, five, [20.0, 20.0, 20.0, 20.0, 30.5], five), GATE_ROWS)
    assert g["wins"] == 4 and not g["passed"]  # one pair is not a win
    g = gate(runs([3.0] * 5, five, [1.0] * 5, five), GATE_ROWS)
    assert abs(g["page_share"] - 3 / 13) < 1e-3 and not g["screen_passed"] and not g["passed"]
    g = gate(runs([30.0] * 5, five, [30.0] * 5, five), GATE_ROWS)
    assert g["wins"] == 0 and not g["improved"] and not g["passed"]
    assert median([3, 1, 2]) == 2 and median([4, 1, 2, 3]) == 2.5 and spread([2.0, 1.0])["median"] == 1.5

    # Pages: rows equal above the boundary; ties at the boundary may differ.
    def row(i, t, sev="major", **extra):
        return {"id": f"id{i}", "severity": sev, "last_receive_time": t, **extra}
    newest = [row(1, "2026-11-29T10:00:09"), row(2, "2026-11-29T10:00:08")]
    tie = [row(i, "2026-11-29T10:00:01") for i in (3, 4, 5)]
    page_b, page_i = newest + tie[:1], newest + [tie[2]]
    assert not compare_pages(page_b, page_i, tie, 2, 3, False)
    assert compare_pages(page_b, [newest[0], newest[0], tie[0]], tie, 2, 3, False)  # a repeated row
    assert compare_pages(page_b, newest + [row(9, "2026-11-29T10:00:01")], tie, 2, 3, False)  # not in the table
    assert compare_pages(page_b, [newest[1], newest[0], tie[0]], tie, 2, 3, False)  # not in order
    assert compare_pages(page_b, page_i, tie, 1, 3, False)  # a row above the boundary is missing
    changed = [newest[0], row(2, "2026-11-29T10:00:08", extra=1)]
    assert compare_pages(page_b, changed + [tie[0]], tie, 2, 3, False)  # another value in a row above
    ui = [row(1, "t9", "critical"), row(2, "t5", "major"), row(3, "t8", "major")]
    assert page_key(ui[0], True) == (1, "t9") and not ordered([page_key(r, True) for r in ui], True)
    assert ordered([page_key(r, True) for r in (ui[0], ui[2], ui[1])], True)
    same, before = boundary_sql(texts["P2"], row(1, "2026-11-29T10:00:00", "major"), True)
    assert "s.code = 2" in same and "s.code < 2" in before and " FROM alerts JOIN (VALUES" in same
    assert "ORDER BY" not in same and "LIMIT" not in before and "last_receive_time <=" in same
    same, before = boundary_sql(texts["P1"], row(1, "2026-11-29T10:00:00"), False)
    assert "s.code" not in same and before.startswith("SELECT count(*) FROM alerts")

    # A whole record, through the table and the summary.
    class BC:
        FAST_INDEX = "x"
    whole = {seq: {arm: [{n: {"execution_ms": 5.0, "shared_hit": 1, "shared_read": 0} for n in names} for _ in range(REPEATS)] for arm in ("B", "I")}
             for seq, names in SEQUENCES.items()}
    t = table(whole)
    assert t["bench-stock"]["B"]["sum"]["median"] == 15.0 and t["bench_page_share"]["B"]["share"] == 0.5
    assert t["bench_page_share"]["B"]["counts"] == ["G1"] and t["stock_page_share"]["B"]["counts"] == ["S1a", "S1b"]
    assert abs(t["stock_page_share"]["B"]["share"] - 1 / 3) < 1e-9 and t["stock_page_share"]["B"]["denominator_ms"] == 15.0
    # The screen is not rounded: just under 25% does not pass.
    under = gate(runs([24.999] * 5, [75.0] * 5, [1.0] * 5, [75.0] * 5), GATE_ROWS)
    assert not under["screen_passed"] and round(under["page_share"], 4) == 0.25
    # Uneven timings: this estimator and median(page) / median(page + count) differ.
    uneven = runs([1.0, 2.0, 9.0], [9.0, 2.0, 1.0], [1.0, 2.0, 9.0], [9.0, 2.0, 1.0])
    of = uneven["bench-onecount"]["B"]
    other = median(part(of, "P1")) / median(sums(of))
    assert page_share(uneven, "bench-onecount", "B")["share"] == 0.5 and abs(other - 0.2) < 1e-9
    assert gate(uneven, GATE_ROWS)["page_share"] == 0.5 and gate(uneven, GATE_ROWS)["page_share_detail"]["denominator_ms"] == 4.0
    record = {"pgtune": {"list": {"repeats": REPEATS, "cutoff": c, "statistics_equal": True, "problems": [],
                                  "table": t, "gate": gate(whole, GATE_ROWS),
                                  "facts": {"P1_boundary_group": 1, "P1_tie_straddles": False,
                                            "P2_boundary_group": 2, "P2_tie_straddles": True}}}}
    text = "\n".join(summary(record))
    assert "No arm follows from it" in text and "not a capacity claim" in text and "Gate: not passed" in text
    small = gate(whole, 1000)
    assert small["passed"] is None and not small["evaluated"] and small["rows"] == 1000
    record["pgtune"]["list"]["gate"] = small
    assert "not evaluated (other row count)" in "\n".join(summary(record))
    print("list_plan self-test: passed")


if __name__ == "__main__":
    self_test()
