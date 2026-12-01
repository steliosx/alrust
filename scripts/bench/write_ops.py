"""The live half of the write case W1: SQL, pgbouncer, Alerta and processes.

NOT EXECUTED. No line of this file has run against a server. write_suite.py
has the order of work and its self-test; the plan is
docs/performance/write-case-pilot-plan.md. The only parts with a test here
are the pure helpers and the SQL texts' shape (--self-test, no server).

PostgreSQL names and behaviour were read in REL_18_STABLE, not tried:
  pg_stat_all_tables has no reset time of its own in 18; a reset of one
    table's counters also sets pg_stat_database.stats_reset (pgstat_reset),
    and counters that fall are refused by reconcile();
  pg_get_wal_block_info(start, end, show_data) of pg_walinspect 1.1 cuts an
    end beyond the flushed position without an error, so the flushed position
    is compared here;
  autovacuum also visits a database that refuses connections
    (autovacuum.c), so a template is vacuumed and analyzed before it is
    closed; CREATE and DROP DATABASE end an autovacuum worker themselves
    (CountOtherDBBackends), so one is not counted as a session.
pgbouncer 1.26.1 (admin.c): KILL <db> sets db_paused and closes that
database's connections; RESUME <db> is an error for a database that is not
paused. An automatic database that is paused is not expired (janitor.c).

`python3 -I`. bench_compare reads sys.argv[1] and BENCH_* when it is imported,
so LiveOps imports it and nothing else does.
"""

import gzip
import http.client
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

# `python3 -I` leaves the script's directory off the path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import write_checks as wc  # noqa: E402
import write_client  # noqa: E402

HERE = Path(__file__).resolve().parent
EXTENSIONS = ("pageinspect", "pg_freespacemap", "pg_walinspect")
DB = {"fresh": "bench_w1_fresh", "aged1": "bench_w1_aged1", "agedm": "bench_w1_agedm", "aged100": "bench_w1_aged100",
      "cell": "bench_w1_cell", "sql": "bench_w1_sql", "real": "bench_w1_real"}
CLIENT_LIMIT_S = {"full": 900, "tiny": 45}


# ------------------------------------------------- pure helpers and SQL texts

def literal(text):
    """A SQL string literal (standard_conforming_strings is on by default)."""
    if "\0" in text:
        raise ValueError("a NUL in a literal")
    return "'" + text.replace("'", "''") + "'"


def array(ids):
    return "ARRAY[" + ",".join(literal(i) for i in ids) + "]::text[]"


def ordered(ids):
    """The ids with their order, as a FROM item with columns id and ord."""
    return f"unnest({array(ids)}) WITH ORDINALITY AS u(id, ord)"


# What target_rows() and rows() give for one alert.
ROW_FIELDS = ("id", "duplicate_count", "value", "status", "event", "severity", "last_receive_id", "history")
TARGET_FIELDS = (*ROW_FIELDS, "resource", "environment", "service", "text", "timeout")


def rows_sql(ids, fields):
    pairs = ", ".join(f"'{f}', " + ("to_json(a.history)" if f == "history" else f'a."{f}"') for f in fields)
    return (f"SELECT json_agg(json_build_object({pairs}) ORDER BY u.ord) FROM {ordered(ids)} "
            "LEFT JOIN alerts a ON a.id = u.id")


def choose_sql(count):
    """The targets, in their order: the plan's query."""
    return ("SELECT json_agg(t.id ORDER BY md5(t.id)) FROM (SELECT id FROM alerts WHERE status = 'open' "
            "AND severity IN ('critical', 'major', 'minor', 'warning') AND customer IS NULL "
            f"ORDER BY md5(id) LIMIT {int(count)}) t")


def pages_sql(ids):
    return ("SELECT json_build_object('relpages', (SELECT relpages FROM pg_class WHERE oid = 'alerts'::regclass), "
            "'targets', json_agg(json_build_object('id', t.id, 'ctid', t.ctid::text, 'block', t.block, "
            "'free', pg_freespace('alerts', t.block)) ORDER BY t.ord)) FROM (SELECT u.ord, a.id, a.ctid, "
            f"(a.ctid::text::point)[0]::bigint AS block FROM {ordered(ids)} JOIN alerts a ON a.id = u.id) t")


def blocks_sql(ids):
    """Per starting block of the ids: line pointers in use and free bytes."""
    return ("SELECT json_agg(json_build_object('block', b.block, "
            "'items', (SELECT count(*) FROM heap_page_items(get_raw_page('alerts', b.block)) WHERE lp_flags <> 0), "
            "'free', (SELECT h.upper::int - h.lower::int FROM page_header(get_raw_page('alerts', b.block)) h))) "
            f"FROM (SELECT DISTINCT (a.ctid::text::point)[0]::bigint AS block FROM alerts a "
            f"WHERE a.id = ANY({array(ids)})) b")


def chunks_sql(ids):
    return ("SELECT json_object_agg(a.id, pg_column_toast_chunk_id(a.history)::text) FROM alerts a "
            f"WHERE a.id = ANY({array(ids)})")


def untouched_sql(ids):
    return ("SELECT json_build_object('alerts', count(*), 'other_digest', md5(string_agg(md5(a::text), '' "
            f"ORDER BY a.id) FILTER (WHERE a.id <> ALL({array(ids)})))) FROM alerts a")


COUNTERS_SQL = """
SELECT json_build_object('at', clock_timestamp()::text, 'ins', t.n_tup_ins, 'upd', t.n_tup_upd, 'del', t.n_tup_del,
    'hot', t.n_tup_hot_upd, 'dead_estimate', t.n_dead_tup, 'mod_since_analyze', t.n_mod_since_analyze,
    'autovacuum', t.autovacuum_count, 'autoanalyze', t.autoanalyze_count,
    'toast_autovacuum', x.autovacuum_count, 'toast_ins', x.n_tup_ins, 'toast_del', x.n_tup_del,
    'db_reset', (SELECT d.stats_reset::text FROM pg_stat_database d WHERE d.datname = current_database()),
    'maintenance_running', (SELECT count(*) FROM pg_stat_progress_vacuum v WHERE v.datname = current_database())
                         + (SELECT count(*) FROM pg_stat_progress_analyze n WHERE n.datname = current_database()))
FROM pg_class c JOIN pg_stat_all_tables t ON t.relid = c.oid JOIN pg_stat_all_tables x ON x.relid = c.reltoastrelid
WHERE c.oid = 'alerts'::regclass"""

# The other tables and the cluster: kept raw with their own times. Their
# interval is not the measured round's, so nothing is computed from them.
UNCERTIFIED_SQL = """
SELECT json_build_object('read_at', clock_timestamp()::text,
    'pg_stat_wal', (SELECT to_json(w) FROM pg_stat_wal w),
    'pg_stat_io', (SELECT json_agg(i) FROM pg_stat_io i WHERE COALESCE(i.reads, 0) + COALESCE(i.hits, 0)
                                                             + COALESCE(i.writes, 0) + COALESCE(i.extends, 0) > 0),
    'tables', (SELECT json_agg(json_build_object('table', s.relname, 'ins', s.n_tup_ins, 'upd', s.n_tup_upd,
                                                 'hot', s.n_tup_hot_upd, 'dead_estimate', s.n_dead_tup))
               FROM pg_stat_user_tables s WHERE s.n_tup_ins + s.n_tup_upd > 0))"""

SIZES_SQL = """
SELECT json_build_object('alerts', pg_relation_size(c.oid), 'toast', pg_relation_size(c.reltoastrelid),
    'toast_index', pg_indexes_size(c.reltoastrelid),
    'indexes', (SELECT json_object_agg(i.indexrelid::regclass::text, pg_relation_size(i.indexrelid))
                FROM pg_index i WHERE i.indrelid = c.oid))
FROM pg_class c WHERE c.oid = 'alerts'::regclass"""

EXTERNAL_TAIL = """
 json_build_object('rows', count(*),
    'external', count(*) FILTER (WHERE pg_column_toast_chunk_id(a.history) IS NOT NULL),
    'size', json_build_object('min', min(pg_column_size(a.history)), 'max', max(pg_column_size(a.history)),
                              'sum', sum(pg_column_size(a.history)))) FROM alerts a"""


def external_sql(ids):
    return f"SELECT{EXTERNAL_TAIL} WHERE a.id = ANY({array(ids)})"


def fpi_sql(start, end):
    """Full-page images of this database in the WAL between two insert
    positions. `flushed`: the end is on disk, so that the reading is whole."""
    for lsn in (start, end):
        high, low = lsn.split("/")
        int(high, 16), int(low, 16)
    return ("SELECT json_build_object('flushed', pg_current_wal_flush_lsn() >= " + literal(end) + "::pg_lsn, "
            "'images', count(*) FILTER (WHERE b.block_fpi_length > 0), "
            "'bytes', COALESCE(sum(b.block_fpi_length), 0), "
            "'alerts_heap_images', count(*) FILTER (WHERE b.block_fpi_length > 0 "
            "AND b.relfilenode = pg_relation_filenode('alerts')), "
            "'toast_images', count(*) FILTER (WHERE b.block_fpi_length > 0 AND b.relfilenode = (SELECT "
            "pg_relation_filenode(c.reltoastrelid) FROM pg_class c WHERE c.oid = 'alerts'::regclass))) "
            f"FROM pg_get_wal_block_info({literal(start)}::pg_lsn, {literal(end)}::pg_lsn, false) b "
            "WHERE b.reldatabase = (SELECT d.oid FROM pg_database d WHERE d.datname = current_database())")


def grow_sql(targets, k, ms):
    """One growth statement: every column that a duplicate sets, with Alerta's
    own array expression, for all targets. `targets` in their order; the
    value is grown_value(target, k), as the real requests send it. Returns the
    first target's id of this statement and the statement's own times."""
    values = ",".join(f"({literal(t['id'])}, {n}, {literal(wc.grown_value(n, k))})" for n, t in enumerate(targets))
    return f"""
WITH n AS MATERIALIZED (
    SELECT v.id, v.ord, v.value, gen_random_uuid()::text AS rid FROM (VALUES {values}) AS v(id, ord, value)),
done AS (
    UPDATE alerts a SET status = a.status, service = a.service, value = n.value, text = a.text, timeout = a.timeout,
        raw_data = NULL, repeat = true, last_receive_id = n.rid,
        last_receive_time = date_trunc('milliseconds', clock_timestamp() AT TIME ZONE 'UTC'),
        tags = ARRAY(SELECT DISTINCT UNNEST(a.tags || ARRAY[]::text[])),
        attributes = a.attributes || '{{"ip": "127.0.0.1"}}'::jsonb,
        duplicate_count = a.duplicate_count + 1, update_time = a.update_time,
        history = (ROW(n.rid, a.event, a.severity, a.status, n.value, a.text, 'value',
                       timestamp '1970-01-01' + {int(ms)} * interval '1 millisecond', 'bench',
                       a.timeout)::history || a.history)[1:{wc.LIMIT}]
    FROM n WHERE a.id = n.id RETURNING a.id)
SELECT json_build_object('updated', (SELECT count(*) FROM done), 'rid', (SELECT n.rid FROM n WHERE n.ord = 0),
    'before', (statement_timestamp() AT TIME ZONE 'UTC')::text,
    'after', (clock_timestamp() AT TIME ZONE 'UTC')::text)"""


def lsn_bytes(lsn):
    high, low = lsn.split("/")
    return (int(high, 16) << 32) + int(low, 16)


def ms_of(seconds):
    return math.floor(seconds * 1000)


def children_of(table, root):
    """The processes whose ancestor is `root`, from pid to (parent, start time)."""
    found, todo = set(), [root]
    while todo:
        parent = todo.pop()
        for pid, (ppid, _) in table.items():
            if ppid == parent and pid not in found and pid != root:
                found.add(pid)
                todo.append(pid)
    return found


# ------------------------------------------------------------------ processes

def process_table():
    """Every process: pid to (parent pid, start time). A pid with the same
    start time is the same process."""
    table = {}
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                raw = Path(f"/proc/{d}/stat").read_text()
            except OSError:
                continue
            fields = raw[raw.rindex(")") + 2:].split()
            table[int(d)] = (int(fields[1]), int(fields[19]))
    return table


def kill_processes(pids):
    problems = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError as e:
            problems.append(f"process {pid}: {e!r}")
    return problems


def kill_children(keep=()):
    """SIGKILL to every process that this one started (by ancestry, never by
    a name), but those in `keep`. The PostgreSQL server is not among them:
    setup.sh started it."""
    return kill_processes(children_of(process_table(), os.getpid()) - set(keep))


def kill_and_exit():
    """The cleanup's own limit is over. The databases stay on the runner."""
    kill_children()
    print("write suite: the cleanup did not end in its time; every process it started was killed", file=sys.stderr,
          flush=True)
    os._exit(3)


def checkout():
    """The checked-out commit, and what is changed or new beside it under
    the two folders that a run reads its source from."""
    def git(*args):
        return subprocess.run(["git", "-C", str(HERE), *args], capture_output=True, text=True, check=True).stdout
    return (git("rev-parse", "HEAD").strip(),
            git("status", "--porcelain", "--untracked-files=all", "--", ":/scripts", ":/.github", ":/reference",
                ":!*/__pycache__/*"))


class LiveOps:
    """What write_suite.py calls. One instance, one stage."""

    def __init__(self, out, profile, rows):
        self.out, self.profile, self.writers, self.proc, self.base = out, profile, [], None, None
        self.server_log, self.pgb, self.held, self.peaks = None, None, set(), {}
        os.environ["PGTUNE_ROWS"] = str(rows)
        if sys.argv[1] != str(out):
            raise RuntimeError("bench_compare takes its output directory from the first argument")
        import bench_compare
        import pgtune_suite
        self.bc, self.pgt = bench_compare, pgtune_suite
        (out / "raw").mkdir(exist_ok=True)
        if profile == "full" and bench_compare.VCPUS != 4:
            raise RuntimeError(f"{bench_compare.VCPUS} vCPUs; the control arm of the plan is for 4")
        self.arm = f"alerta-{bench_compare.VCPUS}x4-pgb-safe-idx-pgt"
        self.record = {}
        bench_compare.seed(self.record)
        pgtune_suite.seed(bench_compare, self.record)
        self.pgb = bench_compare.start_pgbouncer()

    # ---- small ones
    monotonic = staticmethod(time.monotonic)
    sleep = staticmethod(time.sleep)
    time = staticmethod(time.time)  # last: in the class body the name hides the module

    def sql(self, db, text):
        """One statement through stdin (a target list is too long for an
        argument), in its own session, autocommit. Returns the JSON or None."""
        env = dict(os.environ, PGPASSWORD=self.bc.PG["password"])
        r = subprocess.run([str(self.bc.PG_BIN / "psql"), "-X", "-q", "-h", self.bc.PG["host"], "-p",
                            self.bc.PG["port"], "-U", self.bc.PG["user"], "-d", db, "-v", "ON_ERROR_STOP=1", "-tA",
                            "-f", "-"], env=env, input=text + ";\n", capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError(f"psql on {db}: {r.stderr.strip()[:400]} in {text.strip()[:120]!r}")
        return json.loads(r.stdout) if r.stdout.strip() else None

    def admin(self, command):
        return self.pgt.pgbouncer_admin(self.bc, command)

    def environment(self):
        return {"postgres": self.bc.psql("postgres", "SELECT version()"), "arm": self.arm, "seed": self.record,
                "pgbouncer": subprocess.run([self.bc.PGBOUNCER, "--version"], capture_output=True,
                                            text=True).stdout.strip(),
                "settings": self.sql("postgres", "SELECT json_object_agg(name, setting) FROM pg_settings WHERE name IN "
                                     "('shared_buffers', 'max_wal_size', 'checkpoint_timeout', 'full_page_writes', "
                                     "'wal_compression', 'autovacuum_naptime', 'autovacuum_analyze_scale_factor', "
                                     "'autovacuum_vacuum_scale_factor', 'track_counts')"),
                "runner": f"{os.environ.get('RUNNER_OS', '?')} {os.environ.get('ImageVersion', '?')}"}

    # ---- templates
    def exists(self, db):
        return self.bc.psql("postgres", f"SELECT count(*) FROM pg_database WHERE datname = '{db}'") == "1"

    def empty(self, db):
        """No backend on the database, seen from the maintenance database. An
        autovacuum worker does not count: CREATE and DROP DATABASE end it
        themselves, and one is expected on most copies."""
        for _ in range(100):
            if self.bc.psql("postgres", "SELECT count(*) FROM pg_stat_activity WHERE "
                                        f"datname = '{db}' AND backend_type <> 'autovacuum worker'") == "0":
                return True
            time.sleep(0.1)
        return False

    def create(self, name, template_db):
        db = DB[name]
        if self.exists(db):
            raise RuntimeError(f"{db} exists already")
        if not self.empty(template_db):
            raise RuntimeError(f"a backend is on the template {template_db}")
        self.bc.psql("postgres", f"CREATE DATABASE {db} TEMPLATE {template_db}")

    def make_base(self, name):
        there = "SELECT count(*) FROM pg_available_extensions WHERE name = "
        missing = [e for e in EXTENSIONS if self.bc.psql("postgres", there + literal(e)) != "1"]
        if missing:
            raise RuntimeError(f"extensions not available: {missing}")
        self.create(name, self.pgt.SEED_TEMPLATE)
        for e in EXTENSIONS:
            self.bc.psql(DB[name], f"CREATE EXTENSION {e}")
        # The arm's own index (`idx`): without it every duplicate reads the table twice.
        self.bc.psql(DB[name], self.bc.FAST_INDEX)
        self.bc.psql(DB[name], "VACUUM (ANALYZE)")

    def choose_targets(self, name, count):
        return self.sql(DB[name], choose_sql(count))

    def vacuum(self, name):
        self.bc.psql(DB[name], "VACUUM (ANALYZE)")

    def plain_vacuum(self, name):
        self.bc.psql(DB[name], "VACUUM alerts")

    def freeze(self, name):
        """Close a template: its pool held, no backend, and no new session."""
        told = [m for m in (self.hold(name), self.wait_empty(name)) if m]
        if not told:
            self.bc.psql("postgres", f"ALTER DATABASE {DB[name]} WITH ALLOW_CONNECTIONS false")
            told = [] if self.empty(DB[name]) else [f"a backend came to {DB[name]}"]
        return "; ".join(told)

    def make_copy(self, name, template):
        """A writable copy of a frozen template. Only now, when the name has
        its new database, is the pool's hold on it released."""
        self.create(name, DB[template["name"]])
        index = self.bc.psql(DB[name], "SELECT count(*) FROM pg_indexes WHERE tablename = 'alerts' "
                                       "AND indexname = 'alerts_id_pattern'")
        if index != "1":
            raise RuntimeError(f"{DB[name]} does not have the arm's index")
        if name in self.held:
            self.admin(f"RESUME {DB[name]}")
            self.held.discard(name)
        self.disk(f"copy {name}")

    # ---- the server and the writers
    def start_server(self, name, tag):
        if self.proc is not None:
            raise RuntimeError("a server is running")
        self.server_log = open(self.out / f"server-{tag}.log", "w")
        before = children_of(process_table(), os.getpid())
        try:
            self.proc, self.base = self.bc.start(self.arm, DB[name], self.server_log)
        except BaseException:
            # bench_compare.start() keeps its process to itself until it is ready.
            kill_children(keep=before)
            raise

    def stop_server(self):
        """Stop the server. If it had to be killed, its workers may live on
        with another parent: those that were its children before are killed."""
        proc, self.proc, self.base = self.proc, None, None
        if proc is None:
            return None
        table = process_table()
        workers = {p: table[p] for p in children_of(table, proc.pid)}
        try:
            clean = self.bc.stop(proc)
        finally:
            for _ in range(20):  # a worker that has ended may be in the table for a moment
                now = process_table()
                left = [p for p, (_, start) in workers.items() if p in now and now[p][1] == start]
                if not left:
                    break
                time.sleep(0.1)
            kill_processes(left)
            self.server_log.close()
        if not clean or left:
            return f"the server did not stop by itself: {len(left)} workers were killed"
        return None

    def kill_writers(self):
        """Writers that are still running are killed. A finished phase has none."""
        left = [p for p in self.writers if p.poll() is None]
        for p in left:
            p.kill()
            p.wait()
        self.writers = []
        return f"{len(left)} writers were still running" if left else None

    def boundary(self, first):
        """CPU and WAL at a boundary of the measured round. The mark is
        outside the two CPU readings: before the first, after the second."""
        hz = os.sysconf("SC_CLK_TCK")

        def mark():
            m = self.pgt.wal_mark(self.bc)
            return {**m, "lsn_bytes": lsn_bytes(m["lsn"]), "at": time.time()}
        out = {}
        if first:
            out["mark"] = mark()
        out["server_cpu_s"] = self.bc.tree_cpu(self.proc.pid) / hz
        out["postgres_cpu_s"] = self.bc.tree_cpu(self.bc.postmaster_pid()) / hz
        if not first:
            out["mark"] = mark()
        out["at"] = time.time()
        return out

    def run_writers(self, plans, tag, boundaries):
        """Start every writer with the shared start time, take the boundaries,
        wait for the writers and read their files. No reader of the database
        runs between the boundaries."""
        raw, files = self.out / "raw", []
        port = int(self.base.rsplit(":", 1)[1])
        start_at = plans[0]["start_at"]
        for p in plans:
            phase, result = raw / f"phase-{tag}-w{p['number']}.json", raw / f"result-{tag}-w{p['number']}.json.gz"
            if phase.exists() or result.exists():
                raise RuntimeError(f"{phase.name} or {result.name} exists: two phases would share one file")
            phase.write_bytes(p["phase"])
            files.append(result)
            self.writers.append(subprocess.Popen(
                [sys.executable, "-I", str(HERE / "write_client.py"), "127.0.0.1", str(port), str(p["number"]),
                 str(phase), repr(start_at), str(result)], env=dict(os.environ, BENCH_KEY=self.bc.KEY)))
        marks = None
        if boundaries:
            # Late enough that the writers' own start-up is over, early enough to end before the start.
            time.sleep(max(0.0, start_at - 0.7 - time.time()))
            m0 = self.boundary(True)
            m0["done_before_start"] = m0["at"] < start_at
        until, codes = time.monotonic() + CLIENT_LIMIT_S[self.profile], []
        for w in self.writers:
            codes.append(w.wait(timeout=max(0.1, until - time.monotonic())))
        if boundaries:
            marks = [m0, self.boundary(False)]
        self.writers = []
        if any(codes):
            raise RuntimeError(f"writers ended with {codes}")
        if self.proc.poll() is not None:
            raise RuntimeError("the server ended during the phase")
        results = []
        for f in files:
            with gzip.open(f, "rt") as g:
                results.append(json.load(g))
        return results, marks

    # ---- the observers
    def checkpoint(self):
        self.bc.psql("postgres", "CHECKPOINT")

    def target_rows(self, name, ids):
        return self.sql(DB[name], rows_sql(ids, TARGET_FIELDS))

    def rows(self, name, ids):
        return self.sql(DB[name], rows_sql(ids, ROW_FIELDS))

    def pages(self, name, ids):
        return self.sql(DB[name], pages_sql(ids))

    def chunks(self, name, ids):
        return self.sql(DB[name], chunks_sql(ids))

    def sizes(self, name):
        return self.sql(DB[name], SIZES_SQL)

    def untouched(self, name, ids):
        return self.sql(DB[name], untouched_sql(ids))

    def blocks(self, name, ids):
        """Every starting block of the ids; the key is text, as JSON has it."""
        return {str(b["block"]): {"items": b["items"], "free": b["free"]}
                for b in self.sql(DB[name], blocks_sql(ids))}

    def keep(self, name, data):
        (self.out / "raw" / name).write_text(json.dumps(data))

    def warm_reads(self, clients, rounds):
        """FT's phase before the round: `clients` threads of `rounds` GET
        /alerts/count each, over one connection each. It warms the workers,
        their connections and the pool, and writes nothing to `alerts` (the
        key's use and the metrics are other tables). Returns the statuses."""
        port, answered = int(self.base.rsplit(":", 1)[1]), []

        def one():
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
            try:
                for _ in range(rounds):
                    conn.request("GET", "/alerts/count", headers=self.bc.HEADERS)
                    response = conn.getresponse()
                    response.read()
                    answered.append(response.status)
            except (http.client.HTTPException, OSError):
                answered.append(0)
            finally:
                conn.close()
        threads = [threading.Thread(target=one, daemon=True) for _ in range(clients)]
        for t in threads:
            t.start()
        until = time.monotonic() + CLIENT_LIMIT_S[self.profile]
        for t in threads:
            t.join(timeout=max(0.1, until - time.monotonic()))
        if any(t.is_alive() for t in threads):
            raise RuntimeError("the reads before the round did not end in their time")
        return answered

    def counters(self, name="cell"):
        return self.sql(DB[name], COUNTERS_SQL)

    def uncertified(self):
        return self.sql(DB["cell"], UNCERTIFIED_SQL)

    def fpi(self, start, end):
        """Withheld (a reason and no count) when the WAL cannot be read."""
        try:
            return self.sql(DB["cell"], fpi_sql(start, end))
        except (RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
            return {"flushed": False, "withheld": str(e)[:300]}

    def external(self, targets, name):
        out = self.sql(DB[name], external_sql([t["id"] for t in targets]))
        if out["rows"] != len(targets):
            raise RuntimeError(f"{out['rows']} of {len(targets)} targets in {name}")
        return out["external"] / out["rows"], out["size"]

    def full_row(self, name, ident):
        return self.sql(DB[name], f"SELECT to_json(a) FROM alerts a WHERE a.id = {literal(ident)}")

    # ---- growth
    def grow(self, name, targets, k, ms):
        out = self.sql(DB[name], grow_sql(targets, k, ms))
        if out["updated"] != len(targets):
            raise RuntimeError(f"growth statement {k} changed {out['updated']} rows of {len(targets)}")
        return {"receive_id": out["rid"], "value": wc.grown_value(0, k), "create_ms": ms,
                "before_us": wc.micros(out["before"]), "after_us": wc.micros(out["after"])}

    def one_write(self, name, target, value, ms):
        """One real request, its whole body read, and the row's own
        last_receive_time directly after it."""
        conn = http.client.HTTPConnection("127.0.0.1", int(self.base.rsplit(":", 1)[1]), timeout=60)
        try:
            t0 = time.time()
            conn.request("POST", "/alert", body=write_client.body(target, value, ms), headers={
                **self.bc.HEADERS, "Content-Type": "application/json"})
            response = conn.getresponse()
            raw = response.read()
            t1 = time.time()
        finally:
            conn.close()
        if response.status != 201:
            raise RuntimeError(f"a growth request was answered {response.status}")
        body = json.loads(raw)
        if body["id"] != body["alert"]["id"]:
            raise RuntimeError("the answer's two ids differ")
        at = self.bc.psql(DB[name], f"SELECT to_json(last_receive_time) FROM alerts WHERE id = {literal(target['id'])}")
        last = wc.micros(json.loads(at))
        if last is None or last % 1000:
            raise RuntimeError(f"last_receive_time is not a whole millisecond: {at}")
        return {"receive_id": body["alert"]["lastReceiveId"], "value": value, "create_ms": ms, "start_ms": ms_of(t0),
                "end_ms": ms_of(t1), "last_receive_ms": last // 1000,
                "parsed": list(write_client.parse_tail(raw[-write_client.TAIL:])),
                "body_ids": [body["id"], body["alert"]["lastReceiveId"]]}

    # ---- the end of a copy
    def hold(self, name):
        """KILL for this database alone: its server connections close, and a
        client that comes waits. It stays held until make_copy(). With no
        pgbouncer there is nothing to hold; that is a problem, and the copy
        can still be dropped."""
        if self.pgb is None or self.pgb.poll() is not None:
            self.held.add(name)
            return "pgbouncer is not running"
        self.admin(f"KILL {DB[name]}")
        self.held.add(name)
        return None

    def wait_empty(self, name):
        """No backend on the database, and no CREATE of it under way: one
        whose psql was killed at the limit would make it again after the drop."""
        creating = ("FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND state = 'active' "
                    f"AND query LIKE 'CREATE DATABASE {DB[name]} %'")
        self.bc.psql("postgres", f"SELECT count(pg_terminate_backend(pid)) {creating}")
        for _ in range(100):
            if self.bc.psql("postgres", f"SELECT count(*) {creating}") == "0":
                break
            time.sleep(0.1)
        else:
            return f"{DB[name]} is still being created"
        return None if self.empty(DB[name]) else f"a backend is still on {DB[name]}"

    def drop(self, name):
        if name not in self.held:
            return f"{DB[name]} is not held, so it is not dropped"
        self.bc.psql("postgres", f"DROP DATABASE IF EXISTS {DB[name]}")
        return None

    def gone(self, name):
        return f"{DB[name]} still exists" if self.exists(DB[name]) else None

    # ---- disk
    def disk(self, label):
        """Disk in use now, by part; disk_peaks() has the largest of each."""
        usage = shutil.disk_usage(self.bc.WORK)
        parts = self.sql("postgres", "SELECT json_build_object('wal', (SELECT sum(size) FROM pg_ls_waldir()), "
                                     "'databases', (SELECT json_object_agg(datname, pg_database_size(oid)) "
                                     "FROM pg_database WHERE datname LIKE 'bench%'))")
        parts["filesystem_used"], parts["filesystem_free"] = usage.used, usage.free
        total = parts["wal"] + sum(parts["databases"].values())
        for key, v in (("wal", parts["wal"]), ("databases_and_wal", total), ("filesystem_used", usage.used)):
            if v > self.peaks.get(key, {"bytes": -1})["bytes"]:
                self.peaks[key] = {"bytes": v, "at": label}
        return {"label": label, **parts}

    def disk_peaks(self):
        return self.peaks

    def close(self):
        """The end of the stage, whatever came before: writers, server, every
        W1 database, pgbouncer. Returns what went wrong; run_stage() then
        kills any process that is left. The limit raises nothing in here."""
        problems = []

        def attempt(step, *args):
            try:
                told = step(*args)
            except Exception as e:
                told = repr(e)
            if told:
                problems.append(told)
        attempt(self.kill_writers)
        attempt(self.stop_server)
        for name, db in DB.items():
            try:
                there = self.exists(db)
            except Exception as e:
                problems.append(repr(e))
                continue
            if there:
                for step in (self.hold, self.wait_empty, self.drop, self.gone):
                    attempt(step, name)
        if self.pgb is not None:
            attempt(lambda: None if self.bc.stop(self.pgb) else "pgbouncer was killed")
        return problems


def self_test():
    """The pure helpers and the shape of the SQL texts. No server."""
    assert literal("a'b") == "'a''b'" and array(["a", "b'c"]) == "ARRAY['a','b''c']::text[]"
    try:
        literal("a\0b")
        raise AssertionError("accepted")
    except ValueError:
        pass
    ids = ["a1", "a2"]
    texts = {"rows": rows_sql(ids, ROW_FIELDS), "targets": rows_sql(ids, TARGET_FIELDS), "pages": pages_sql(ids),
             "blocks": blocks_sql(ids), "chunks": chunks_sql(ids), "untouched": untouched_sql(ids),
             "choose": choose_sql(2000), "external": external_sql(ids), "fpi": fpi_sql("0/1A", "1/FF"),
             "grow": grow_sql([{"id": "a1"}, {"id": "a'2"}], 3, 1_764_000_000_123), "counters": COUNTERS_SQL,
             "uncertified": UNCERTIFIED_SQL, "sizes": SIZES_SQL}
    for name, text in texts.items():
        depth, quoted = 0, False
        for ch in text:
            quoted ^= ch == "'"
            depth += 0 if quoted else (ch == "(") - (ch == ")")
            assert depth >= 0, (name, "a bracket closes too early")
        assert depth == 0 and not quoted and ";" not in text, (name, depth, quoted)
        assert text.lstrip().split()[0] in ("SELECT", "WITH"), name
    assert "ORDER BY u.ord" in texts["rows"] and "WITH ORDINALITY" in texts["rows"] and "LEFT JOIN" in texts["rows"]
    assert "'history', to_json(a.history)" in texts["rows"] and 'a."timeout"' in texts["targets"]
    assert "LIMIT 2000" in texts["choose"] and "md5(id)" in texts["choose"]
    assert "<> ALL(ARRAY['a1','a2']::text[])" in texts["untouched"]
    grow = texts["grow"]
    assert "('a1', 0, 'g0003-0000'),('a''2', 1, 'g0003-0001')" in grow and "[1:100]" in grow
    assert "1764000000123 * interval '1 millisecond'" in grow and "MATERIALIZED" in grow
    for column in ("status", "service", "value", "text", "timeout", "raw_data", "repeat", "last_receive_id",
                   "last_receive_time", "tags", "attributes", "duplicate_count", "update_time", "history"):
        assert f" {column} = " in grow, column
    fields = grow[grow.index("ROW("):grow.index(")::history")]
    assert [fields.index(x) for x in ("n.rid", "a.event", "a.severity", "a.status", "n.value", "a.text", "'value'",
                                      "timestamp", "'bench'", "a.timeout")] == sorted(
        fields.index(x) for x in ("n.rid", "a.event", "a.severity", "a.status", "n.value", "a.text", "'value'",
                                  "timestamp", "'bench'", "a.timeout"))
    assert "'0/1A'::pg_lsn, '1/FF'::pg_lsn, false" in texts["fpi"] and "reldatabase" in texts["fpi"]
    for bad in ("0/1A'", "x", "0/G"):
        try:
            fpi_sql("0/1", bad)
            raise AssertionError(f"accepted: {bad}")
        except ValueError:
            pass
    assert lsn_bytes("1/A0") - lsn_bytes("0/FFFFFF00") == 0x1A0
    assert ms_of(1764000000.1239) == 1764000000123
    tree = {1: (0, 0), 2: (1, 5), 3: (2, 6), 4: (1, 7), 5: (9, 8), 9: (5, 9)}
    assert children_of(tree, 1) == {2, 3, 4} and children_of({1: (0, 0)}, 1) == set()
    table = process_table()
    child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"])
    try:
        assert child.pid in children_of(process_table(), os.getpid()) and os.getpid() in table
        assert process_table()[child.pid][1] >= table[os.getpid()][1]
        assert kill_children(keep=[child.pid]) == [] and child.poll() is None
        assert kill_children() == [] and child.wait(timeout=10) == -signal.SIGKILL
    finally:
        child.kill()
        child.wait()
    assert len(set(DB.values())) == len(DB) and all(d.startswith("bench_w1_") for d in DB.values())
    # write_suite.py's model has every operation that its order calls, and so does this class.
    import inspect

    import write_suite
    called = {n for n, f in inspect.getmembers(write_suite.FakeOps, inspect.isfunction)
              if not n.startswith("_") and n not in ("op", "write_one", "duplicate")}
    for name in called:
        live, model = getattr(LiveOps, name), getattr(write_suite.FakeOps, name)
        if name not in ("time", "monotonic", "sleep"):
            want = [p.name for p in inspect.signature(model).parameters.values()][1:]
            got = [p.name for p in inspect.signature(live).parameters.values()][1:]
            assert len(want) == len(got), (name, want, got)
    print("write_ops self-test: passed (helpers and SQL texts only; no server)")


if __name__ == "__main__":
    if sys.argv[1:] != ["--self-test"]:
        raise SystemExit("write_ops.py is started by write_suite.py; alone it has --self-test only")
    self_test()
