# The write case W1: pilot plan

**Source only. Nothing here runs.** No pilot and no full run has been made or
is approved; each needs Codex's agreement for that exact run. The index
comparison (W2) is not part of this file. Times, sizes and thresholds below
are the plan's own; where a figure is expected and not read, it says so.

The sources are `scripts/bench/write_client.py` (one writer),
`scripts/bench/write_checks.py` (the pure checks and their self-test),
`scripts/bench/write_suite.py` (the order of work, the rules that score a
cell, and a self-test on a model), `scripts/bench/write_db.py` (which database
a stage may touch, and when the WAL may be read; the live half and the model
both inherit it) and `scripts/bench/write_ops.py` (SQL, pgbouncer, Alerta and
processes). **No line of `write_ops.py` has been executed against a server.**
The self-tests show the order of work and the rules, and which statements are
sent for a database. They show nothing about what the SQL or the processes do.

## Stages and their limits

Each stage is started by hand and refused without `--agreed` and the full
checked-out commit, and with a changed file in the checkout's scripts,
workflows or reference. No workflow starts any of them. Each stage needs its
own fresh cluster: it refuses to start when any database named `bench...`
exists, before it makes one, and the two seed databases stay at its end.

- **check** (correctness only): 1,000 alerts, 16 targets, one repetition of
  five cells (B and C1 and FT and A1 at c = 8, B at c = 1). It reads no
  performance counter and has no settling wait, and it is never scored. A
  successful run needs **at least 1,242 workload requests and, beside them,
  the readiness probes**: 1,000 `POST /alert` for the seed through Alerta
  (`bench_compare.seed()`), and after the seed a fixed list of 242
  (`tiny_requests()`): 2 for the growth to depth 3, 32 for the aging, and
  48, 48, 32, 32 and 48 for B, C1 and FT at c = 8 (FT: 16 reads and 16
  writes), B at c = 1, and A1 (8 clients, 2 and 4 requests each). The probes
  are the polls of each of the eight server starts (the seed, the growth, the
  aging and the five cells) until it answers; their number depends on how long
  a start takes. Limit: 240 s, then 60 s for the cleanup; after that every
  process that it started is killed. It verifies: the fixture and the
  arm's index, the extensions, the target rules, the growth
  statement against real requests, aging, every check of a phase and of the
  rows, the untouched rows, FT's page check, and the copy's life from its
  creation to the proof that it is gone. It does not verify the counters, the
  settling, the WAL readings, depth 100 or the size. Its 16 targets are
  another profile and never the 2,000 of the gate.
- **pilot**: the middle depth (below), 2,000 targets of 100,000 alerts.
  Limit 2,400 s, then 120 s.
- **cells**: the 30 cells, or named ones. It needs the record of a complete
  pilot of the same commit, and the middle depth is an input and never chosen
  here. Limit 3,900 s, then
  180 s. No split into jobs is fixed, and none is decided before there are
  agreed timing and disk measurements that include preparation and cleanup.
  The bulk alerts get random ids, so each stage chooses its targets from its
  own seed: **the pilot, the cells stage and any two parts of it are
  independent samples of targets** and never a paired comparison. Cells that
  are compared with each other must be in one stage, on one fixture. The
  record of each stage has the commit and the digest of its target list; the
  cells stage's also has the digest of the pilot's file and the names of its
  cells. With one fresh cluster for each stage, `pilot.json` must be carried
  from the pilot's job to the cells' job.

## The arm, the templates and one copy at a time

- The arm is the control, `alerta-4x4-pgb-safe-idx-pgt`, and a full stage
  needs 4 vCPUs. The index (FAST_INDEX) is made in the template "fresh"
  before it is frozen, and every copy is checked for it.
- Templates: "fresh" (depth 1), and the aged ones at depth 1, the middle
  depth and 100, each a copy of "fresh". A template is closed when its pool
  is held, no backend is on it, and it refuses connections. (An autovacuum
  worker does not count as one here or below: CREATE and DROP DATABASE end
  it themselves.) Every copy first
  checks, from the maintenance database, that no backend is on the template.
- The receive ids of the aging are the template's ledger, by the alert's own
  id; every cell gets its own copy of it.
- **Ownership.** Every `CREATE DATABASE` of a stage asks for its own random
  OID, noted before the statement is sent. A database is the stage's if and
  only if the one that has the name now has an OID that the stage asked for.
  Only such a database has its sessions waited for or is dropped, in a cell's
  end and in the stage's. pgbouncer's `KILL` is sent for it, and for a name
  that the stage asked for and that has no database now (its own `CREATE` may
  not have ended). A database of another session with one of the names is left
  as it is, and the stage stops. A `CREATE` whose client was
  killed at the limit is known by the OID in its text: it is ended, or, if it
  commits first, its database is dropped. (Between the check of the OID and
  the `DROP` another session could replace the database: PostgreSQL drops by
  name. The check does not exclude that moment.)
- **Depth.** A template gets its name's depth only when every one of its
  targets has that many history entries, read from the table after the aging
  and the VACUUM; every cell checks it again on its own copy, for all the
  targets, before its first request; and a fraction of external storage is
  accepted only when the least and the greatest depth of all the targets in
  the same statement are the depth that it is recorded for.
- One writable copy exists at a time and always has the same name. At the
  end of a cell, also after an error or at the limit: the writers are
  stopped, then the server; pgbouncer's `KILL` is given for that database
  alone; the maintenance database must show no backend on it; it is dropped,
  and its absence is checked. The hold (`RESUME`) is released only when the
  next copy of that name exists. If any step fails, no further cell starts.
- Disk in use is recorded at each copy and each cell's end (the benchmark's
  databases, the WAL, the file system), with the peak of each.

## Counters: when a reading is complete

The pool stays warm: nothing is killed between phases. After the aging, the
phase before the measured one, and the measured rounds, the suite waits 11 s
and then reads the cumulative statistics, each time in a new session, until
the alerts table's row updates since the phase's start are exactly three
times the accepted writes. Two equal readings are not an end: both can be
stale. An idle backend is expected to have flushed after about 10 s; that is
an opportunity and not an upper bound, so after 20 s without equality the
cell is not scored. More updates than expected, an insert or a delete, a
counter that falls, or a statistics reset ends the wait at once and the cell
is not scored. If the phase before the measured one is not reconciled, the
measured rounds are not run.

The reconciliation covers the alerts table's row updates and HOT updates and
nothing else. TOAST, the other tables, `pg_stat_wal`, `pg_stat_io` and dead
rows are kept raw with their own read times and no figure is computed from
them; dead rows are PostgreSQL's estimate. PostgreSQL 18 has no reset time
for one table; a reset of one table's counters also sets the database's, and
a fall of any counter is refused.

CPU and the WAL insert position are read at the two boundaries of the
measured rounds, before any observer: the first directly before the shared
start (it must be complete before it, or the cell is not scored), the second
directly after the last writer has ended. In the first the WAL position is
read before the CPU, in the second after it, so the CPU interval holds
neither reading. The WAL bytes are the cluster's.

## The question

How much does a realistic duplicate cost in the control arm alone
(`alerta-4x4-pgb-safe-idx-pgt`, 100,000 alerts): many targets, changing
values, growing history, and the first write to each target (targets can
share a page, so the report says how many do). The first
statement of these reports (fillfactor has little to improve) rests on one
alert written many times; W1 measures at the configured fillfactor and makes
no claim about changing it. A claim about fillfactor needs a comparison of
settings.

## Targets and population

- 2,000 targets, `ORDER BY md5(id) LIMIT 2000` over the alerts that are open,
  severity critical, major, minor or warning, and `customer IS NULL`. Their
  list is recorded before the fixture is frozen: id, severity, event, status,
  ctid (starting heap block).
- The report gives the number of distinct starting heap blocks next to the
  target count (`start_blocks()`), because targets can share a page.
- No other alert is made: the alerts of a copy are exactly the fixture's.

## Middle depth

Depth of history per cell: 1, the middle depth and 100. The middle depth is
chosen once, by the pilot, with the cell's own payload, and used for every
arm. Two people must choose the same one:

- **Population:** the 2,000 targets of the fixture, grown on a scratch copy
  to every depth from 1 to 99. The growth is done in SQL with Alerta's own
  array expression (`(entry || history)[1:100]`), one statement per depth,
  with the cell's payload: each entry has a new random UUID id, the cell's
  texts and user, `grown_value(target, k)` for the k-th entry (the same length
  as a cell's values and never equal to one), and a time that is
  one millisecond later than the entry before it. Nothing else is grown or
  sampled. The statement sets every column that a duplicate sets
  (`dedup_alert` and then, with the default plugins, `update_tags` and
  `update_attributes`; the add-on's default `safe` leaves these statements as
  they are), and no other. The templates of Cm and C100 are grown the same
  way. A `VACUUM alerts`
  after every ten statements keeps the table's size in bounds; it changes no
  row.
- **Comparison with real requests.** The first target in the list is also
  grown to depth 99 by 98 real requests, one after the other, on a second
  scratch copy of the same template (so its row starts equal). The requests
  carry the same values, texts and `createTime`s as the SQL growth. After
  request 98 the two rows are compared column by column; a difference, or a
  column that is in none of these classes, stops the pilot:
  - *Not written by a duplicate, equal to the template in both rows:* `id`,
    `resource`, `event`, `environment`, `severity`, `correlate`, `group`,
    `origin`, `type`, `create_time`, `customer`, `previous_severity`,
    `trend_indication`, `receive_time`, `update_time`.
  - *Written, deterministic, equal in both rows:* `status`, `service`,
    `value`, `text`, `timeout`, `raw_data` (null: the request sends none),
    `repeat` (true), `duplicate_count` (the template's plus 98), `tags`, and
    `attributes` (the template's with `ip` from the plugin `remote_ip`; the
    SQL uses the address that the real requests come from). Tags are
    compared as a set with no tag twice, because `DISTINCT UNNEST` gives no
    order.
  - *History:* the same number of entries in the same order, and for each
    entry nine of the ten fields exactly equal (event, severity, status,
    value, text, type, update_time, user, timeout). The entries of the
    template are equal in all ten.
  - *Generated ids, by correspondence and not by value:* in the real row the
    entry of request k has the `lastReceiveId` that request k was answered
    with; in the synthetic row the entry of statement k has the id that
    statement k generated. In both rows every generated id occurs once in the
    history, and `last_receive_id` is the id of the newest entry.
  - *Server time:* `last_receive_time` is the server's own clock at the
    duplicate (alert.py 285-298, stored to the millisecond), so the two rows
    differ and a literal comparison would refuse a valid fixture. It is read
    after every real request and must lie between that request's start, cut
    to the millisecond, and its end (wall clock of the same machine; both
    read around the request), and never fall from one request to the next.
    In the synthetic row it must lie inside the statement that wrote it.
  The client's ids are cross-checked here too: for each of the 98 answers the
  whole body is kept and parsed as JSON, and its `id`, `alert.id` and
  `alert.lastReceiveId` must equal what `parse_tail()` reads from the last
  8,192 bytes of that same body. A difference stops the pilot.
- **Fraction:** of these 2,000, the share whose history is stored externally
  (`pg_column_toast_chunk_id(history)` is not null). The record holds the
  fraction at every depth and the number at each end.
- **Rule** (`mid_depth()`): the first depth from 2 to 99 whose fraction is
  at least one half (exactly one half counts), while the depth before it,
  with depth 1 as the baseline, was below one half. A fraction that rises,
  falls and rises again takes the first crossing.
- **Fallback:** 50, fixed now, if there is no such crossing, and also if
  depth 1 is already at or above one half. A missing depth stops the choice
  (an error, never a guess). `pg_column_size` of the history is recorded at
  every depth from 1 to 100 (depth 100 by one more growth statement, after
  the comparison).

## Payload and cells

- Every request carries its target's own environment, resource, event,
  severity, service, text and timeout, a value, and a `createTime`. It carries
  no tags and no attributes (a duplicate merges them, so sending them would
  not change the row; the ones already stored stay).
- `createTime` is the phase's base time (later than every seeded entry) plus
  one millisecond per request of the writer. Alerta takes the new entry's
  `update_time` from it and reads the current value by the newest one, so a
  tie could choose the wrong previous value. The client therefore never sends
  a tie to a target.
- The value is `value(target, k)` for the k-th write of a target (a fixed
  length, tested, and different from every seeded value and every earlier
  one), across warm-up and measured rounds. The value changes with each write
  in the C cells. B and A1 send the
  target's stored newest value (the newest history entry's value).
- Cells: A1 (one target, fixed value, eight clients, one hot row; a
  contention case and not a "number of targets" comparison), B (2,000 targets,
  fixed value), C1, Cm, C100 (value changes, depth 1, middle, 100), and FT
  (below). Every cell has one writer per 250 targets at c = 8 (eight writers)
  or 2,000 targets at c = 1. Rounds, warm-up and repetitions are
  fixed here: warm-up one whole round, measured two rounds at c = 8 and one
  at c = 1, three repetitions of every cell; the results at c = 8 and at c = 1
  are each reported separately and never averaged.
- The set is 30 cells: A1, B, C1, Cm and C100 at c = 8 (15 with three
  repetitions), B and C1 at c = 1 (6), C1 on a fresh copy at c = 8 (3), and
  FT at c = 8 and at c = 1 (6). A1 writes the same totals as the others, split
  over eight clients: 2,000 as warm-up and 4,000 measured, all to one row.
- The aged copy (two whole rounds of fixed-value duplicates over every
  target through Alerta, then `VACUUM (ANALYZE)`) is the main state; "fresh"
  (the template as it is, full pages) is used for C1 only and for FT.
- A phase is planned before its writers start (`phase_plan()`): which writer
  has which targets, its rounds, its base time, the values, the start, and
  the digest of the file that the writer reads. Every check of a phase uses
  that plan and the rows; a result's own rounds, base or total are only
  compared with it. The base of the measured phase is later than every
  `createTime` of the warm-up (`next_base()`), and the base of the warm-up
  is later than every seeded entry and every aging write.

## What is recorded for each cell

- **Pages, at three points:** after the fixture is built, after the aging
  rounds and the `VACUUM (ANALYZE)` (aged copy only), and immediately before
  the measured rounds. At each: the free bytes of the targets' pages from
  `pg_freespacemap` as a spread (minimum, quartiles, maximum; an estimate),
  the number of targets whose ctid changed since the point before, and of
  those the number whose block changed, and `relpages`. No claim that a page
  has room is made from the construction alone.
- **Per write, over the measured rounds only:** the server's CPU and
  PostgreSQL's CPU (the postmaster's process tree) in ms, and WAL bytes (the
  cluster's, by insert position, see "Counters"). Beside them the time of the
  round and the rate, p50 and p99 of a write, the alerts table's updates and
  HOT updates, and the sizes of the table, TOAST and each index before and
  after. A figure whose interval is not established is absent.
- **Full-page images:** counted in the WAL itself between the two insert
  positions, for this database only (`pg_get_wal_block_info` of
  `pg_walinspect`), because `pg_stat_wal` has no reading that is certain to
  hold the measured rounds and only them. The function cuts an end that is not
  on disk yet without an error, so the flushed position is compared with the
  end in a statement of its own, and the WAL is read only after that statement
  said that the end is on disk. If it did not, or the WAL cannot be read (a
  segment that is gone, no extension) or the answer is not a whole reading,
  the figure is withheld with the reason; nothing is taken from a part. The
  table says in how many of the scored repetitions the figure is valid, and
  names the others. The cluster's WAL insert bytes are another figure with
  its own label.
- **Flags, for each repetition:** a checkpoint that completed inside the
  measured interval, or that the counters already show (requested or timed);
  one that only began may be missed. And an autovacuum or autoanalyze of
  `alerts` or of its TOAST table that the counters show between the two
  readings (wider than the interval). A flag is printed beside the number in
  every table that shows it. A repetition without one is not shown to be free
  of maintenance: a run that has not reported yet is not in the counters.
- **Maintenance stays on:** autovacuum and autoanalyze are part of the
  control. Two things are kept apart. *Observed* is what the counters show,
  for the phase before the measured one and for the measured rounds, with the
  raw readings of both ends in the record. *Estimated eligibility* is
  arithmetic, for `alerts` alone (its TOAST table has an observed flag and no
  estimate): the changes since the last analyze (or the estimated dead rows)
  at the interval's end against the threshold from the settings and
  `reltuples`. It says only that a launcher that came then could have started
  one. A new copy has 100,000 rows and zero counters, so the threshold for an
  analyze is 10,050 changed rows, 3,350 writes of three updates. At c = 8 the
  measured rounds alone are 12,000 updates. At c = 1 they are 6,000, below it:
  there it can be crossed only together with the 6,000 of the warm-up, and
  when depends on when maintenance last ran. FT at either c has 6,000 and no
  warm-up, and stays below. Every group in which one scored repetition has a
  flag (or observed maintenance before the measured rounds) is printed again
  with each repetition's values, its flags and its estimate on its own line.
- Every repetition's values and the spread; a median is never given alone.

## First touch (FT)

FT is labelled **"first write per target after read preparation"**. It is a
fresh copy of the template, 2,000 targets each written once with a changing
value, no warm-up of a target, c = 8 and c = 1, scored on their own and not
averaged with the other cells. It is not the cost of a warm duplicate path:
the handler of a duplicate can still incur first-use costs. Like every other
cell, its targets, their pages and every other row are read before the
measured round, the same rows in the same order at the same point, so the
table is in memory and only the first write is new.

- **Warming without writing to `alerts`.** Before the measured round, 8
  clients send 50 `GET /alerts/count` each. That warms the server's workers,
  their connections and the pool, and it writes to the key and the metrics
  tables only. (An earlier version sent 400 duplicates to one more alert, the
  "warm identity". Its new row versions go to any page with room, so they
  could land on a target's page, and on the small fixture almost always
  would: the page check would then refuse a correct run. The duplicate path
  itself is therefore not warmed: each backend's first write also loads that
  path's catalog entries. Codex agreed to the reads in place of the writes,
  74d458bc, A.) Every read must be answered 200, the alerts
  table's counters must not move, every target's whole row (`md5(a::text)`, so
  every column and not only those that the observers name) and ctid must be
  the same, and the line pointers in use and the free bytes (from `pageinspect`)
  of every target's block must be the same before and after. Both readings of
  the blocks are kept beside the results. A change makes the cell unscored.
- The counters are reconciled after the reads; then comes a CHECKPOINT, then
  the first boundary and the first write.
- **What it reports.** One first write for each target. It does not follow
  that each page has one: the report says how many of the 2,000 targets share
  a starting block with another target, and how many targets the fullest
  block holds. The alerts-table update and HOT update deltas over
  the round, for the table (PostgreSQL counts per table, so no per-writer
  share exists), with the distinct starting blocks.
  "Two of three updates HOT" is a hypothesis (three row updates per
  duplicate under `safe`, the first on a full page); it is checked and not
  assumed. The spread of the request times per writer is given.
- **Space.** Free bytes of the targets' pages come from
  `pg_freespacemap` and are labelled as estimates. The suite first checks
  that this extension and `pageinspect` are available
  (`pg_available_extensions`) and refuses the cell if not. Full-page images and checkpoints are in the measurement
  record.

## Checks (a failed one makes the cell unscored)

The checks of plan, answers, history, row, ids, A1, middle depth and external
storage are pure functions with a self-test that runs a model of Alerta's
duplicate and a list of changed copies, each of which must be caught. The
untouched-rows digest, the page check before FT, the checkpoint and autovacuum
flags, the page record and the comparison with real requests need the
database and belong to the suite (`write_suite.py`, `write_ops.py`: written,
not executed).

- **Phase** (`phase_problems()`). Exactly one result for each planned writer;
  every target has exactly one writer (A1: every writer the one target
  alone); the base is later than the phase before. Each result has the
  planned number, start, base, rounds, number of targets, total and
  phase-file digest, so a short report that agrees with itself, or one whose
  planned `createTime` base is shifted, is caught. A uniform positive shift of
  the observed request offsets is not detected. The writer was ready before
  the start.
- **Population** (`population_problems()`). Before the first write and after
  the last one, the rows read from the database are the 2,000 distinct
  intended alerts (one for A1), in their order. The number is a constant and
  never the length of a query's result. The score takes no profile: a plan
  that is not the full table's, another request total, another number of
  alerts, or the 16 targets of the check stage is not scored.
- **Answers.** Every request of a writer is 201, names its target's alert,
  has a lastReceiveId that is not the alert's own id, and the requests are
  exactly the planned sequence of target, round and createTime
  (`answers_problems()`, `planned_requests()`), so FT's "each target once" is
  a checked fact and not an inference from a count. No request starts before
  the start or before the writer's last one ended.
- **One connection.** The client cannot open a second one. If a whole answer
  ends the connection while requests are still planned, the writer stops
  without a retry and records it, and the phase is not scored; after the
  last answer a close is allowed. Request times are of the monotonic clock,
  tied to the shared start once.
- **Joining.** `accepted()` takes values and times from the plan and ids from
  the answers; `rows_problems()` checks every target's row with them and
  keeps the ids seen in the cell.
- **History, all ten fields including timeout, changing value.** Start from
  the target's actual seed array; for every write whose value differs from
  the newest value, prepend the entry the write must have made (its id is the
  write's lastReceiveId, type `value`, the request's time, the key's user, the
  sent timeout), and keep the newest 100. The retained seed entries must equal
  the originals exactly, type and order included. The seeded oldest entry has
  type `new`, so the seed array is never rebuilt. First touch is this rule
  too.
- **History, fixed value (B, A1).** Every value sent is the stored one, and
  the whole history (ten fields, in order) equals the one before the first
  write, compared directly and whatever was sent: an entry that agrees with a
  wrong request is still an error. An empty starting history is refused.
- **Row.** Final value and status, the event and severity unchanged,
  `duplicate_count` by exactly the number of accepted writes, and
  `last_receive_id` equal to the last answer's, for the warm-up phase and the
  measured phase apart.
- **Receive ids.** Fresh (not the target's seed id, not any history id, and
  not one seen for the target in an earlier phase, the aging included; a
  fixed-value write leaves its id in no history entry) and distinct within
  the target. The alert's stable id and the nested
  response's `lastReceiveId` are distinct things: the id is the target's, the
  lastReceiveId is the request's.
- **A1 only.** No order of completion is assumed: the answers' count, the
  duplicate_count sum, the ids' freshness and distinctness over both phases, the row's event and
  severity, and that its `last_receive_id` is one of the answers' ids.
- **Untouched.** The alert count is unchanged, and so is a digest of every
  whole row that the cell does not write: in A1 that is all the other 1,999
  targets too. The reading of a target has the digest of its whole row as
  well, in every cell, so the observers read the same in each.
- A checkpoint or an autovacuum in a measured interval flags the cell (above).

## Retention

Per depth and cell, of the targets whose history is external at the start
(`retention()`), how many keep the same external value id and how many get a
new one, plus how many become inline. Targets inline at the start are counted
apart. The earlier synthetic result of Codex (48 updates over 24 identities,
none of 24 external values surviving) is quoted only as context and is
neither repeated nor contradicted by W1.

## Not claimed

Nothing on a steady state over hours, readers during writes, other
environments, correlation, replication, the middle depth of another payload,
or the cost of an index. That the history (its read, the rewrite of the array,
its external storage) dominates the cost of a duplicate with another value is
a hypothesis: W1 can show a cost that rises with depth, and it cannot
attribute that cost to any one of them.
