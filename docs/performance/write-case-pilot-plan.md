# The write case W1: pilot plan

**Source only. Nothing here runs.** No pilot and no full run has been made or
is approved; each needs Codex's agreement for that exact run. The index
comparison (W2) is not part of this file. Times, sizes and thresholds below
are the plan's own; where a figure is expected and not read, it says so.

The sources are `scripts/bench/write_client.py` (one writer) and
`scripts/bench/write_checks.py` (the pure checks and their self-test). The
suite that builds the fixture and runs the cells is the next step; this file
fixes what it must do.

## The question

How much does a realistic duplicate cost in the control arm alone
(`alerta-4x4-pgb-safe-idx-pgt`, 100,000 alerts): many targets, changing
values, growing history, and the first write to each page. The first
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
- One more alert, not a target and not on a target's page, is the warm
  identity (below). It is made before the template is frozen.

## Middle depth

Depth of history per cell: 1, the middle depth and 100. The middle depth is
chosen once, by the pilot, with the cell's own payload, and used for every
arm. Two people must choose the same one:

- **Population:** the 2,000 targets of the fixture, grown on a scratch copy
  to every depth from 1 to 99. The growth is done in SQL with Alerta's own
  array expression (`(entry || history)[1:100]`), one statement per depth,
  with the cell's payload: each entry has a new random UUID id, the cell's
  texts and user, `value(target, k)` for the k-th write, and a time that is
  one millisecond later than the entry before it. Nothing else is grown or
  sampled. One target is also grown to depth 99 by real requests; its
  entries and row must equal the synthetic ones column by column (ids
  excepted), otherwise the pilot stops.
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
  the depths 1, the chosen one and 100.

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

## First touch (FT)

FT is a fresh copy of the template, 2,000 targets each written once with a
changing value, no warm-up of a target, c = 8 and c = 1, scored on their own
and not averaged with the other cells.

- **Warming without writing to a target.** The server's workers and the pool
  are warmed by 400 requests (8 clients of 50) to the warm identity, before
  the target pages are written. The warm-up is expected to change the warm
  row's page only. That is not proved by the targets' ctid: a ctid stays the
  same while a new version of another row lands on the target's page. So the
  record has, before and after the warm-up, for every target's starting block
  and for the warm row's block: the number of line pointers in use (from
  `pageinspect`) and the free bytes. A change in a target's block makes the
  cell unscored. The warm row's block is recorded and expected to change.
- The counters of the cell are read after the warm-up and a CHECKPOINT, and
  before the first target write.
- **What it reports.** The alerts-table update and HOT update deltas over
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

The checks of answers, history, row, ids, A1, middle depth and external
storage are pure functions with a self-test that runs a model of Alerta's
duplicate and a list of changed copies, each of which must be caught. The
untouched-rows digest, the warm-up block check, the checkpoint flag and the
page record need the database and belong to the suite (not written yet).

- **Answers.** Every request of a writer is 201, names its target's alert,
  has a lastReceiveId that is not the alert's own id, and the requests are
  exactly the planned sequence of target, round and createTime
  (`answers_problems()`, `planned_requests()`), so FT's "each target once" is
  a checked fact and not an inference from a count.
- **History, all ten fields including timeout, changing value.** Start from
  the target's actual seed array; for every write whose value differs from
  the newest value, prepend the entry the write must have made (its id is the
  write's lastReceiveId, type `value`, the request's time, the key's user, the
  sent timeout), and keep the newest 100. The retained seed entries must equal
  the originals exactly, type and order included. The seeded oldest entry has
  type `new`, so the seed array is never rebuilt. First touch is this rule
  too.
- **History, fixed value (B, A1).** The whole history equals the one before
  the first write: no entry is added.
- **Row.** Final value and status, the event and severity unchanged,
  `duplicate_count` by exactly the number of accepted writes, and
  `last_receive_id` equal to the last answer's, for the warm-up phase and the
  measured phase apart.
- **Receive ids.** Fresh (not the target's seed id, not any history id) and
  distinct within the target. The alert's stable id and the nested
  response's `lastReceiveId` are distinct things: the id is the target's, the
  lastReceiveId is the request's.
- **A1 only.** No order of completion is assumed: the answers' count, the
  duplicate_count sum, the ids' freshness and distinctness, and that the row's
  `last_receive_id` is one of the answers' ids.
- **Untouched.** The alert count is unchanged and a digest of every row that
  is not a target is unchanged, warm identity excluded (it is recorded).
- A checkpoint in a measured interval is recorded and flags the cell.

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
or the cost of an index. A duplicate with another value is dominated by the
read of the history, the rewrite of the array and the external storage; W1
does not tell these apart.
