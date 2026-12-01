"""The write case W1: which databases a stage may touch, and when the WAL may
be read. The decisions are here, and write_ops.LiveOps and the model in
write_suite.py both inherit them; each brings the single steps only.

Ownership. Every CREATE DATABASE of a stage asks for its own random OID, and
the OID is noted before the statement is sent. A database is this stage's if
and only if the database that has the name now has an OID that this stage
asked for. So a name that another session holds is never held, closed or
dropped, not even after this stage was refused its creation, and a database
that a CREATE of this stage made after its psql was killed is still known.
Read in dbcommands.c of REL_18_STABLE, not tried: an OID of 16384 or more is
accepted from anyone who may create a database, one that is in use is refused.

Standard library only; run with `python3 -I`; `--self-test` needs no server.
"""

import secrets
import sys


class Databases:
    """The steps that the subclass brings (names are the suite's own):
    db(name), find(name) -> the OID now or None, issue_create(name, source,
    oid), creating(name, oid, end) -> is that very CREATE still running (and
    end it), empty(db), kill_pool(name) -> a problem or None,
    resume_pool(name), drop_now(name), pause()."""

    TRIES = 100

    def __init__(self):
        # `unsure`: the OIDs whose CREATE was not seen to end well.
        self.issued, self.held, self.unsure = {}, set(), set()

    def ours(self, name):
        """None: no such database. Otherwise, is it one that this stage made?"""
        oid = self.find(name)
        return None if oid is None else oid in self.issued.get(name, ())

    def create(self, name, source):
        """A new database from `source` (a database's own name)."""
        if self.find(name) is not None:
            raise RuntimeError(f"{self.db(name)} exists already")
        if not self.empty(source):
            raise RuntimeError(f"a backend is on the template {source}")
        # Far from the counter that PostgreSQL itself takes OIDs from.
        oid = 2 ** 30 + secrets.randbelow(2 ** 30)
        self.issued.setdefault(name, []).append(oid)  # before the statement: its outcome may stay unknown
        self.unsure.add(oid)
        self.issue_create(name, source, oid)
        if self.find(name) != oid:
            raise RuntimeError(f"{self.db(name)} is not the database that was asked for")
        self.unsure.discard(oid)

    def release(self, name):
        """The pool may connect again: `name` has its new database."""
        if name in self.held:
            self.resume_pool(name)
            self.held.discard(name)

    def hold(self, name):
        """No connection of the pool to this database from here on. Nothing
        is held for a name that this stage never asked for, or that is
        another's now (drop() says so)."""
        if name not in self.issued or self.ours(name) is False:
            return None
        told = self.kill_pool(name)
        self.held.add(name)
        return told

    def end_creates(self, name):
        """No CREATE of this stage under way: one whose psql was killed at
        the limit would make the database after the drop."""
        for oid in self.issued.get(name, ()):
            if oid not in self.unsure:
                continue
            for k in range(self.TRIES):
                if not self.creating(name, oid, end=k == 0):
                    break
                self.pause()
            else:
                return f"{self.db(name)} is still being created"
        return None

    def wait_empty(self, name):
        """No CREATE of this stage under way, then no backend on the database."""
        told = self.end_creates(name)
        if told:
            return told
        if not self.ours(name):
            return None
        return None if self.empty(self.db(name)) else f"a backend is still on {self.db(name)}"

    def drop(self, name):
        told = self.ours(name)
        if told is None:
            return None
        if told is False:
            return f"{self.db(name)} is not of this stage: it is left as it is"
        if name not in self.held:
            return f"{self.db(name)} is not held, so it is not dropped"
        self.drop_now(name)
        return None

    def gone(self, name):
        return f"{self.db(name)} still exists" if self.find(name) is not None else None

    def sweep(self):
        """The end of the stage: every name that it asked for, and no other.
        Returns the problems; a step that fails does not stop the next."""
        problems = []

        def attempt(step, name):
            try:
                told = step(name)
            except Exception as e:
                told = repr(e)
            if told:
                problems.append(told)
        for name in self.issued:
            # First, because the database of an unfinished CREATE may not be there yet.
            attempt(self.end_creates, name)
            try:
                there = self.find(name) is not None
            except Exception as e:
                problems.append(repr(e))
                continue
            if there:
                for step in (self.hold, self.wait_empty, self.drop, self.gone):
                    attempt(step, name)
        return problems


def refuse_used_cluster(databases):
    """One stage for one cluster: the seeds that a stage makes stay, so a
    second stage is refused here, before anything is made."""
    if databases:
        raise RuntimeError(f"not a fresh cluster: {sorted(databases)} exist; each stage needs its own")


def read_fpi(flushed, scan, start, end):
    """Full-page images of the WAL from `start` to `end`. `flushed(end)` is a
    statement of its own and comes first: pg_get_wal_block_info() cuts an end
    that is not on disk yet without an error, and a reading of the flushed
    position in the same statement may be later than the cut. Returns
    {"complete": True, ...the counts} or {"complete": False, "withheld": why}."""
    def withheld(why):
        return {"complete": False, "withheld": why}
    try:
        told = flushed(end)
        if told is not True:
            return withheld(f"the end {end} is not on disk yet ({told!r})")
        counts = scan(start, end)
    except Exception as e:
        return withheld(str(e)[:300])
    if not isinstance(counts, dict) or any(type(counts.get(f)) is not int or counts[f] < 0
                                           for f in ("images", "bytes", "alerts_heap_images", "toast_images")):
        return withheld(f"not a reading: {counts!r}"[:300])
    return {"complete": True, **counts}


class Killed(BaseException):
    """The self-tests' stand-in for what ends a psql at the limit."""


class Model(Databases):
    """The cluster, as the two subclasses meet it: name to OID."""

    TRIES = 3

    def __init__(self):
        super().__init__()
        self.oids, self.log, self.running, self.busy, self.pool, self.mode = {"src": 1}, [], {}, set(), None, None

    def db(self, name):
        return "db_" + name

    def find(self, name):
        return self.oids.get(name)

    def issue_create(self, name, source, oid):
        self.log.append(("create", name))
        if self.mode == "refused":
            self.oids[name] = 7  # another session was faster
            raise RuntimeError("exists")
        if self.mode in ("runs", "commits", "stays"):
            self.running[oid] = name
            raise Killed
        self.oids[name] = oid if self.mode != "other" else 8

    def creating(self, name, oid, end):
        if oid not in self.running:
            return False
        self.log.append(("creating", name, end))
        if self.mode == "stays":
            return True
        if end:
            if self.mode == "commits":
                self.oids[name] = oid
            return True
        del self.running[oid]
        return False

    def empty(self, db):
        return db not in self.busy

    def kill_pool(self, name):
        self.log.append(("kill", name))
        return self.pool

    def resume_pool(self, name):
        self.log.append(("resume", name))

    def drop_now(self, name):
        self.log.append(("drop", name))
        del self.oids[name]

    def pause(self):
        self.log.append(("pause",))


def self_test():
    def end(m, name="x"):
        return [m.hold(name), m.wait_empty(name), m.drop(name), m.gone(name)]
    # A whole life, two times.
    m = Model()
    for _ in range(2):
        m.create("x", "src")
        m.release("x")
        assert m.held == set()  # the next drop needs its own hold
        assert 2 ** 30 <= m.find("x") < 2 ** 31 and m.ours("x") is True
        assert not m.unsure and end(m) == [None] * 4 and m.ours("x") is None and m.held == {"x"}
    assert m.log == [("create", "x"), ("kill", "x"), ("drop", "x"), ("create", "x"), ("resume", "x"), ("kill", "x"),
                     ("drop", "x")]
    assert len(set(m.issued["x"])) == 2 and m.sweep() == []
    # A database that was there before: refused, and no step touches it. Also
    # when an earlier database of that name was this stage's and its hold stays.
    for earlier in (False, True):
        m = Model()
        if earlier:
            m.create("x", "src")
            end(m)
        m.oids["x"], m.log = 99, []
        try:
            m.create("x", "src")
            raise AssertionError("created")
        except RuntimeError as e:
            assert "exists already" in str(e)
        told = end(m)
        assert told == [None, None, "db_x is not of this stage: it is left as it is", "db_x still exists"], told
        assert m.oids["x"] == 99 and m.log == []
        m.busy = {"db_x"}  # its sessions are not this stage's to report or to wait for
        assert m.wait_empty("x") is None
        assert m.sweep() == (told[2:] if earlier else []) and m.oids["x"] == 99 and m.log == []
    # A name that was never asked for is not touched by the sweep either.
    m = Model()
    m.oids["y"] = 5
    m.create("x", "src")
    assert m.sweep() == [] and m.oids == {"src": 1, "y": 5} and ("kill", "y") not in m.log
    # Another session makes the name between the check and the statement, or
    # in place of this stage's own.
    m = Model()
    m.mode = "refused"
    try:
        m.create("x", "src")
        raise AssertionError("created")
    except RuntimeError:
        pass
    assert end(m)[2:] == ["db_x is not of this stage: it is left as it is", "db_x still exists"]
    assert m.oids["x"] == 7 and ("kill", "x") not in m.log and m.held == set()
    assert len(m.sweep()) == 2 and m.oids["x"] == 7
    m = Model()
    m.mode = "other"
    try:
        m.create("x", "src")
        raise AssertionError("created")
    except RuntimeError as e:
        assert "not the database that was asked for" in str(e)
    assert end(m)[2] and m.oids["x"] == 8 and m.sweep() and m.oids["x"] == 8
    m = Model()
    m.create("x", "src")
    m.hold("x")
    m.oids["x"] = 6
    assert m.drop("x") and m.oids["x"] == 6 and m.wait_empty("x") is None
    # A CREATE of this stage that was interrupted: ended, or (if it commits first) dropped.
    for mode, by_sweep in (("runs", False), ("commits", False), ("runs", True), ("commits", True)):
        m = Model()
        m.mode = mode
        try:
            m.create("x", "src")
            raise AssertionError("created")
        except Killed:
            pass
        assert m.find("x") is None and m.running and m.unsure == set(m.issued["x"])
        told = m.sweep() if by_sweep else end(m)
        assert told == ([] if by_sweep else [None] * 4), (mode, told)
        assert "x" not in m.oids and not m.running and ("creating", "x", True) in m.log, mode
        assert (("drop", "x") in m.log) == (mode == "commits")
    # An earlier CREATE of the same name that ended well is not asked about.
    m = Model()
    m.create("x", "src")
    end(m)
    asked = []
    m.creating = lambda name, oid, end: asked.append(oid)
    m.mode = "runs"
    try:
        m.create("x", "src")
    except Killed:
        pass
    m.wait_empty("x")
    assert asked == [m.issued["x"][1]] and len(m.issued["x"]) == 2
    m = Model()
    m.mode = "stays"
    try:
        m.create("x", "src")
    except Killed:
        pass
    assert "still being created" in m.wait_empty("x") and m.log.count(("pause",)) == Model.TRIES
    assert m.sweep() == ["db_x is still being created"]
    # A busy template, a busy copy, a copy that is not held, a pool that is not there.
    m = Model()
    m.busy = {"src"}
    try:
        m.create("x", "src")
        raise AssertionError("created")
    except RuntimeError as e:
        assert "a backend is on the template src" in str(e) and m.issued == {} and m.log == []
    m = Model()
    m.create("x", "src")
    assert "not held" in m.drop("x") and m.ours("x") is True
    m.busy = {"db_x"}
    assert m.wait_empty("x") == "a backend is still on db_x"
    m.pool = "no pool"
    assert m.hold("x") == "no pool" and m.drop("x") is None and m.gone("x") is None
    m = Model()
    m.release("x")
    assert m.log == []
    m.create("x", "src")
    m.drop_now = lambda name: None
    assert m.sweep() == ["db_x still exists"]

    def broken(name):
        raise ValueError("broken")
    m.kill_pool = broken
    m.held.clear()
    assert len(m.sweep()) == 3 and "broken" in m.sweep()[0] and "not held" in m.sweep()[1]
    m.find = broken
    told = m.sweep()
    assert len(told) == 1 and "broken" in told[0]

    refuse_used_cluster([])
    try:
        refuse_used_cluster(["bench_seed"])
        raise AssertionError("accepted")
    except RuntimeError as e:
        assert "not a fresh cluster" in str(e) and "bench_seed" in str(e)

    # The WAL is scanned only after the end was seen on disk.
    counts = {"images": 4, "bytes": 9, "alerts_heap_images": 1, "toast_images": 0}
    calls = []

    def reading(flushed=True, got=counts):
        calls.clear()

        def first(end_):
            calls.append(("flushed", end_))
            if isinstance(flushed, Exception):
                raise flushed
            return flushed

        def second(a, b):
            calls.append(("scan", a, b))
            if isinstance(got, Exception):
                raise got
            return got
        return read_fpi(first, second, "0/1", "0/9")
    assert reading() == {"complete": True, **counts} and calls == [("flushed", "0/9"), ("scan", "0/1", "0/9")]
    for flushed in (False, None, "t", 1, RuntimeError("no connection")):
        told = reading(flushed)
        assert told["complete"] is False and told["withheld"] and calls == [("flushed", "0/9")], flushed
        assert set(told) == {"complete", "withheld"}
    for got in (RuntimeError("requested WAL segment has already been removed"), None, {}, [],
                {**counts, "images": None}, {**counts, "bytes": "9"}, {**counts, "images": -1},
                {**counts, "toast_images": True}, {k: v for k, v in counts.items() if k != "alerts_heap_images"}):
        told = reading(got=got)
        assert told["complete"] is False and told["withheld"] and set(told) == {"complete", "withheld"}, got
    print("write_db self-test: passed (a model; no server)")


if __name__ == "__main__":
    if sys.argv[1:] != ["--self-test"]:
        raise SystemExit("write_db.py is used by write_suite.py; alone it has --self-test only")
    self_test()
