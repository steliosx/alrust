"""alerta_fast: start-up patches for an unmodified Alerta 9.1.0 (PostgreSQL).

Not a fork: Alerta is installed as released, and this one file replaces a
few of its functions when the server starts. Serve it in place of
`alerta.app:create_app()`:

    gunicorn --pythonpath <this directory> ... alerta_fast:app

ALERTA_FAST selects the patches, comma-separated. The default is "safe":
reuse, nolog, onecount and nosentry, which leave every write of Alerta as
it is. `hot` changes when and how surely two counters are written,
`noecho` leaves out a write that changes nothing, and `savedq` keeps the
SQL of searches in the worker's memory, so each is never on unless it is
named: ALERTA_FAST=safe,hot,noecho,savedq. `page` adds one route and is
never on unless it is named.
  reuse     One PostgreSQL connection per worker thread, kept between
            requests, in place of a new connection per request. A request
            ends with ROLLBACK (Alerta commits its own writes), so no open
            transaction passes to the next request. A kept connection is
            replaced before a request, never reused, when: the server has
            closed it or sent anything while it was idle (checked on the
            socket, with no round trip); the server has reported that the
            session is read-only or on a standby (`in_hot_standby`,
            `default_transaction_read_only`; no round trip); a statement
            failed in the request that used it; the ROLLBACK failed; or it
            is older than ALERTA_FAST_CONN_MAX_AGE seconds (default 300).
            A failed request is never sent again by this file.
            For a failover (Patroni or any other): where a new connection
            goes is the deployment's choice (a proxy that follows the
            leader, or several hosts in DATABASE_URL with
            target_session_attrs=read-write), as for Alerta as released.
            While new connections reach a standby, each request makes its
            own, as Alerta as released does.
            Not covered: session state that a plugin leaves behind (SET,
            temporary tables, advisory locks) stays on the connection, and
            ROLLBACK does not undo what a plugin committed. Check custom
            plugins before using `reuse` with them.
  hot       OPT-IN, best effort. The two writes that every request makes to
            one shared row are collected in the process and written about
            once a second (ALERTA_FAST_FLUSH_SECONDS, default 1.0) by one
            thread per worker on its own connection: the API key's use
            count and last-used time, and the `metrics` timers and
            counters. Key verification itself is not cached. What changes:
              late:      `GET /keys` and `/management/metrics` are behind
                         by up to the interval, and by longer while the
                         database cannot be written; the last-used time
                         is the time of the write, not of the request;
              lost:      a worker that is killed, or that stops while the
                         database cannot be written, loses what it had
                         not written. A stop that needs no kill writes it;
              too high:  a batch whose commit succeeded on the server but
                         was reported to the worker as failed is written
                         again.
            Do not use `hot` where key-use counts or metrics must be exact.
  noecho    OPT-IN. After a plugin's post-receive or action hook returns the
            alert (the default `forwarder` plugin always does, with or
            without a destination), Alerta writes the alert's tags and
            attributes again: two more UPDATEs, each with its own commit,
            and each with `WHERE id=... OR id LIKE ...`, which reads the
            whole table. With `noecho` the row is first read by its id
            (primary key). When the stored tags are the same set, with no
            tag twice and no NULL, the tags are not written. When
            PostgreSQL renders the stored attributes and the document that
            would be written as the same jsonb text, the attributes are
            not written. The comparison is made in PostgreSQL, with
            Alerta's own adaptation of the document, so 1, 1.0,
            1.0000000000000001 and true all differ. In every other case
            Alerta's own statement runs unchanged. The same holds for
            `PUT /alert/<id>/attributes` and the status and action paths,
            which use the same two functions.
            Kept: Alerta's function commits the request's connection, so
            a left-out write commits it too. What a plugin wrote earlier
            in the request without a commit is committed at the same
            point as in Alerta as released.
            What changes when a write is left out:
              order:     Alerta's write stores the tags in the order of a
                         Python set, which differs from worker to worker.
                         Without the write the stored order stays;
              race:      a change that another request commits between
                         this read and Alerta's write is overwritten by
                         Alerta as released. Without the write it stays;
              other ids: Alerta's statement has `id LIKE '<id>%'`, so it
                         also overwrites every other alert whose id
                         begins with this id, and `_` and `%` in this id
                         are wildcards there (possible only with ids
                         that a client chose). Without the write those
                         rows stay as they are;
              triggers:  an installation that added its own UPDATE
                         trigger or rule to `alerts` does not see the
                         two UPDATEs that changed nothing. Alerta itself
                         has no trigger. The row's xmin does not change
                         and no WAL is written for it.
  savedq    OPT-IN. For a search (`q=`) Alerta parses the text with
            pyparsing and writes the SQL condition and its values, again
            for every request, also when a dashboard sends the same saved
            search every few seconds. Alerta's PostgreSQL code calls the
            parser in two places: the alert lists (/alerts, /alerts/count
            and the other alert queries) and the blackout list
            (/blackouts). Both call it with the text and the default
            field only, so `savedq` serves both.
            With `savedq` each worker keeps, for the last
            ALERTA_FAST_SAVEDQ_ENTRIES (default 256) different pairs of
            search text and default field (`q.df`, or Alerta's default),
            what Alerta's own parser returned: the SQL condition and the
            names and values of its parameters. The next request with the
            same pair gets the same condition and a new dict of the same
            values, and Alerta's parser does not run. That is all that is
            saved: the parse and the writing of the condition. A kept
            answer comes from the two texts only; nothing of the request,
            the caller or the user goes into it.
            Not kept and not changed: the result of a search, the alerts,
            the customer scope, the key or token check, the dates, the
            page, the sort order and every other parameter. Alerta adds
            those to the condition after the parser, for each request,
            and each request reads the database.
            The parser is always called, and nothing is kept, for: a
            search that the parser refuses (the same error each time); a
            text of more than ALERTA_FAST_SAVEDQ_BYTES bytes with its
            field (default 2048); a parser object that is not exactly
            Alerta's class; an answer that is not one string and a dict
            of strings.
            Your own parser code. `savedq` is for Alerta's parser as
            released, not changed while the worker runs:
              - Your own grammar, or Alerta's grammar changed in place,
                at any time (another `query_expr` object, a copy of it,
                or a new parse action on one of its parts, for example):
                leave `savedq` out of ALERTA_FAST, or call
                `alerta_fast.savedq_disable()` before the first request
                (for example in your WSGI file, after the import of
                alerta_fast). The patch cannot see such a grammar: it
                takes the grammar object that it finds at start-up as
                Alerta's. With `savedq` on, a caller can then get the
                answer that your grammar gave to another caller.
                Importing your code before alerta_fast is not enough
                for a grammar.
              - At start-up, when QueryParser.parse or one of the parser's
                functions (the `to_sql` and `__init__` of its Search
                classes, `_next_param`) is not the function of Alerta's
                file, `savedq` stays off and says so in the log. Your
                function is called as before.
              - At each call the patch compares the grammar object
                (`query_expr`) and those functions with the ones of
                start-up. When one was replaced after start-up, `savedq`
                goes off for the rest of the worker's life and forgets
                what it kept.
              - savedq_disable() turns `savedq` off for this worker and
                forgets what it kept. There is no call to turn it on
                again.
              - A function put around QueryParser.parse after start-up
                gets the kept answer as it would get the parser's.
            When off, each call goes to the parser, one thread at a time.
            One thread at a time: Alerta's parser is called by one thread
            of the worker at a time (a lock), and a thread that waited
            looks in the store again before it parses. In one run of
            scripts/bench/savedq_check.py without the lock, 18 of 2400
            answers to eight threads differed from the answers to one
            thread. The cause is not confirmed: Alerta's parser alone gave
            no difference in the next run. The lock stays until it is.
            Alerta as released has no such lock.
            The server does not start with `savedq` when the installed
            postgres/queryparser.py is not the file of Alerta 9.1.0 (git
            blob 346ff01a). Memory: at most the entries times (the text,
            the condition and the values). No search text and no value is
            logged or counted by name; `savedq_stats` has numbers only.
  alertlinks OPT-IN. Reuse the alert link prefix on the current request
            when serializing ordinary alert IDs with an HTTP(S) base URL.
            For example, set ALERTA_FAST=safe,alertlinks. Custom model URL
            helpers keep their behavior. Unusual IDs and bases use Alerta's
            original helper. The alert and history models share one prefix.
  page      OPT-IN. An admin status route for this add-on:
            GET /management/fastpath, JSON. What it returns is a fixed list:
            the state of each patch in this worker, counts since this worker
            started (or "unknown" where the number is not one), whether the
            forwarder plugin is listed, whether its destinations are
            confirmed empty, not empty or unknown, and hints. No query or search text, no part
            of DATABASE_URL, no key, no alert, no plugin name other than
            forwarder, no exception text.
            Who: a caller that Alerta itself authenticates (its own
            permission check) with admin:management, and with a login, and
            not bound to a customer. With CUSTOMER_VIEWS on, an empty
            customer list is not enough: it is also what a credential has
            that says nothing about customers. API keys and Hawk cannot
            show more and are refused. For a token, AuthProxy and Basic the
            login must be one that Alerta's own customer lookup gives all
            customers (ADMIN_USERS, or a customer entry '*' for that login);
            '*' only through a group or a role is refused. Who may change
            those entries is Alerta's administration, not this file's. An
            AuthProxy user that is in an Alerta group can get 503: Alerta's
            own lookup fails for it.
            Everyone else gets a fixed answer, 401 or 403 (503 for a
            database fault), and no part of the page. The answers are `private,
            no-store`. A CORS preflight is a matter of the deployment.
            Start: the route is not registered, and none of its counters is
            installed, when AUTH_REQUIRED is off, when SECRET_KEY is empty or
            Alerta's shipped default (that value is public), or when the
            path is taken; one log line says which. If the configuration becomes that way later, the
            route refuses every request.
            A proxy that Alerta trusts (AUTH_PROXY) decides who the caller
            is: only a proxy that removes those headers from its clients may
            reach this route. That is Alerta's trust, not this file's.
            `page` counts calls in the paths it names, so a server with it
            on is not the server of any published number. Limits: a
            connection that was dropped at the end of a request shows as
            `opened`, not `replaced`; code that calls the module's own
            _orig_update_tags or _orig_update_attributes is counted as a
            write of the call that is running; Alerta's own 405 and its
            list of routes (GET /) are Alerta's, not this file's. The page
            logs only at the start, before any request (a log line written
            during a request carries the request's URL, with a key in it).
            An AuthProxy header that is present and blank is refused.
  nolog     Alerta formats every SQL statement for a debug message before
            the logger checks its level. Skip that unless DEBUG is on.
  onecount  The list and the count read severity and status totals with
            two scans of the same rows. Read both with one grouped query.
            Its answer is kept for the one HTTP request only (on Flask's
            request object). An application context can be held open over
            several requests by your own code, so it is not used for this.
            Outside a request (a tool with an application context only),
            Alerta's two queries run as released.
  nosentry  Alerta starts the Sentry SDK even with no SENTRY_DSN, which
            wraps every request. When no DSN is set, only Alerta's own
            start-up call (in alerta.app, when it is imported) is left
            out. Every other call of sentry_sdk.init, as from a plugin of
            your own, goes to the SDK, during and after the start.
  fastdates Opt in to native millisecond formatting in this application's
            stock HTTP JSON provider for ordinary, timezone-naive datetimes
            from year 1000. Every other value uses the installed encoder.

Written against Alerta 9.1.0 (f4312727). The names it replaces are checked
at start-up: a release that moves one of them stops the server with a
message instead of running half-patched. Standard library plus what Alerta
already installs.
"""

import atexit
import logging
import os
import select
import threading
import time

SAFE = ("reuse", "nolog", "onecount", "nosentry")
ALL = SAFE + ("hot", "noecho", "savedq", "alertlinks", "fastdates", "page")
FEATURES = set()
for _name in os.environ.get("ALERTA_FAST", "safe").split(","):
    if _name == "safe":
        FEATURES.update(SAFE)
    elif _name in ALL:
        FEATURES.add(_name)
    elif _name:
        raise SystemExit(f"ALERTA_FAST: unknown patch {_name!r}; known: safe, {', '.join(ALL)}")
MAX_AGE = float(os.environ.get("ALERTA_FAST_CONN_MAX_AGE", "300"))
FLUSH_SECONDS = float(os.environ.get("ALERTA_FAST_FLUSH_SECONDS", "1.0"))
log = logging.getLogger("alerta.fast")
_expected = {}  # patch -> [(owner, attribute, what the patch put there)], with `page` only


def _record(name, *bindings):
    """For `page`: what a patch installed, by identity (a function's module
    does not say which function it is). Without `page` nothing is kept."""
    if "page" in FEATURES:
        _expected.setdefault(name, []).extend((owner, attr, vars(owner)[attr]) for owner, attr in bindings)


from flask import g, has_request_context, request  # noqa: E402
from psycopg2 import extensions as _ext  # noqa: E402

_nosentry_state = ("not_applicable", "sentry_dsn_set")
if "nosentry" in FEATURES and not os.environ.get("SENTRY_DSN"):
    import sys
    # Alerta's own call is made when alerta.app is imported: too late if it is there.
    _nosentry_state = (("on", "applied_at_start") if "alerta.app" not in sys.modules
                       else ("not_applicable", "imported_before"))
    import sentry_sdk

    _sdk_init = sentry_sdk.init

    def _init_except_stock_startup(*args, **kwargs):
        # Stock Alerta 9.1.0 initializes an unconfigured SDK when its module loads.
        caller = sys._getframe(1)
        if (sentry_sdk.init is _init_except_stock_startup and not os.environ.get("SENTRY_DSN")
                and caller.f_code.co_name == "<module>" and caller.f_globals.get("__name__") == "alerta.app"
                and not args and kwargs.keys() == {"integrations", "release"}):
            return None
        return _sdk_init(*args, **kwargs)

    sentry_sdk.init = _init_except_stock_startup
    try:
        import alerta.app  # noqa: E402
    finally:
        if sentry_sdk.init is _init_except_stock_startup:
            sentry_sdk.init = _sdk_init
else:
    import alerta.app  # noqa: E402

from alerta.database.backends.postgres import base as _pg  # noqa: E402
from alerta.models import metrics as _metrics  # noqa: E402

Backend = _pg.Backend


def _require(owner, *names):
    for name in names:
        if not callable(getattr(owner, name, None)):
            raise SystemExit(f"alerta_fast: {owner.__name__}.{name} not found; this Alerta "
                             "release is not the one the patches were written for")


# ------------------------------------------------------------------ reuse

_local = threading.local()


def _discard(conn):
    try:
        conn.close()
    except Exception:
        pass


def _usable(conn):
    """False when the server closed the connection or sent anything while it
    was idle (a shutdown or termination message, or end of file), or when
    the session is read-only by the server's own report. Both are read
    from what the client already has: no round trip."""
    try:
        if conn.closed or select.select([conn.fileno()], [], [], 0)[0]:
            return False
        status = conn.info.parameter_status
        return status("in_hot_standby") != "on" and status("default_transaction_read_only") != "on"
    except Exception:
        return False


def _get_db(self):
    if "db" not in g:
        conn = getattr(_local, "conn", None)
        if conn is not None and _local.pid != os.getpid():
            conn = None  # made before a fork: the parent's, not ours to close
        if conn is not None and (time.monotonic() - _local.born > MAX_AGE or not _usable(conn)):
            _discard(conn)
            conn = None
        if conn is None:
            conn = self.connect()
            _local.conn, _local.born, _local.pid = conn, time.monotonic(), os.getpid()
        g.db = conn
    return g.db


def _teardown_db(self, exc):
    conn = g.pop("db", None)
    if conn is None:
        return
    try:
        # A failed statement (for example a write on a server that is now
        # read-only) or a lost connection: do not keep it. Nothing is retried.
        healthy = conn.info.transaction_status in (_ext.TRANSACTION_STATUS_IDLE,
                                                   _ext.TRANSACTION_STATUS_INTRANS)
        conn.rollback()
    except Exception:
        healthy = False
    if not healthy:
        _discard(conn)
        if getattr(_local, "conn", None) is conn:
            _local.conn = None


if "reuse" in FEATURES:
    _require(Backend, "get_db", "teardown_db", "connect")
    Backend.get_db = _get_db
    Backend.teardown_db = _teardown_db
    _record("reuse", (Backend, "get_db"), (Backend, "teardown_db"))

# -------------------------------------------------------------------- hot

_lock = threading.Lock()        # the pending numbers
_flush_lock = threading.Lock()  # one flush at a time, and the flush connection
_state = {"pid": None, "conn": None}
_keys = {}     # key or key id -> uses
_rows = {}     # (type, group, name) -> [title, description, count, total_time]

_KEY_SQL = ("UPDATE keys SET last_used_time=NOW() at time zone 'utc', count=count + %s "
            "WHERE id=%s OR key=%s")
_ROW_SQL = {
    "timer": ('INSERT INTO metrics ("group", name, title, description, count, total_time, type) '
              "VALUES (%(group)s, %(name)s, %(title)s, %(description)s, %(count)s, %(total_time)s, 'timer') "
              'ON CONFLICT ("group", name, type) DO UPDATE '
              "SET count=metrics.count + %(count)s, total_time=metrics.total_time + %(total_time)s"),
    "counter": ('INSERT INTO metrics ("group", name, title, description, count, type) '
                "VALUES (%(group)s, %(name)s, %(title)s, %(description)s, %(count)s, 'counter') "
                'ON CONFLICT ("group", name, type) DO UPDATE SET count=metrics.count + %(count)s'),
}


def _started():
    """Called with _lock held. One flusher per process, started on first use."""
    pid = os.getpid()
    if _state["pid"] == pid:
        return
    if _state["pid"] is not None:
        # A forked child: the pending numbers and the connection are the parent's.
        _keys.clear()
        _rows.clear()
        _state["conn"] = None
    _state["pid"] = pid
    threading.Thread(target=_flusher, name="alerta-fast-flush", daemon=True).start()
    atexit.register(flush)


def _flusher():
    while True:
        time.sleep(FLUSH_SECONDS)
        flush()


def flush():
    """Write the pending numbers. On failure they are kept for the next try."""
    with _flush_lock:
        with _lock:
            if _state["pid"] != os.getpid() or not (_keys or _rows):
                return
            keys, rows = dict(_keys), {k: list(v) for k, v in _rows.items()}
            _keys.clear()
            _rows.clear()
        try:
            conn = _state["conn"]
            if conn is None or conn.closed:
                conn = _state["conn"] = alerta.app.db.connect()
            cursor = conn.cursor()
            # One order in every worker, so two flushes cannot deadlock.
            for key in sorted(keys):
                cursor.execute(_KEY_SQL, (keys[key], key, key))
            for (kind, group, name) in sorted(rows):
                title, description, count, total_time = rows[(kind, group, name)]
                cursor.execute(_ROW_SQL[kind], {"group": group, "name": name, "title": title,
                                                "description": description, "count": count,
                                                "total_time": total_time})
            conn.commit()
        except Exception as e:
            log.warning("flush failed, will retry: %r", e)
            if _state["conn"] is not None:
                _discard(_state["conn"])
                _state["conn"] = None
            with _lock:
                for key, n in keys.items():
                    _keys[key] = _keys.get(key, 0) + n
                for k, v in rows.items():
                    cur = _rows.setdefault(k, [v[0], v[1], 0, 0])
                    cur[2] += v[2]
                    cur[3] += v[3]


def _update_key_last_used(self, key):
    with _lock:
        _started()
        _keys[key] = _keys.get(key, 0) + 1


def _add_row(kind, metric, count, total_time):
    with _lock:
        _started()
        cur = _rows.setdefault((kind, metric.group, metric.name),
                               [metric.title, metric.description, 0, 0])
        cur[2] += count
        cur[3] += total_time


def _stop_timer(self, start, count=1):
    elapsed = self._time_in_millis() - start
    _add_row("timer", self, count, elapsed)
    self.count = (self.count or 0) + count
    self.total_time = (self.total_time or 0) + elapsed


def _inc(self, count=1):
    _add_row("counter", self, count, 0)
    self.count = (self.count or 0) + count


if "hot" in FEATURES:
    _require(Backend, "update_key_last_used", "connect")
    _require(_metrics.Timer, "stop_timer", "_time_in_millis")
    _require(_metrics.Counter, "inc")
    Backend.update_key_last_used = _update_key_last_used
    _metrics.Timer.stop_timer = _stop_timer
    _metrics.Counter.inc = _inc
    _record("hot", (Backend, "update_key_last_used"), (_metrics.Timer, "stop_timer"), (_metrics.Counter, "inc"))

# ----------------------------------------------------------------- noecho

if "noecho" in FEATURES:
    _require(Backend, "update_tags", "update_attributes", "_fetchone")
    _orig_update_tags = Backend.update_tags
    _orig_update_attributes = Backend.update_attributes

    def _same_tags(stored, sent):
        """The same set of strings, and neither list has a tag twice."""
        if not isinstance(stored, list) or not isinstance(sent, list):
            return False
        if not all(isinstance(t, str) for t in stored + sent):
            return False
        return len(set(sent)) == len(sent) and sorted(stored) == sorted(sent)

    def _noecho_update_tags(self, id, tags):
        row = self._fetchone("SELECT * FROM alerts WHERE id=%(id)s", {"id": id})
        if row is not None and _same_tags(row.tags, tags):
            self.get_db().commit()  # Alerta's _updateone commits here
            return row
        return _orig_update_tags(self, id, tags)

    def _noecho_update_attributes(self, id, old_attrs, new_attrs):
        # Alerta's own first two lines; its function repeats them with the
        # same result.
        old_attrs.update(new_attrs)
        attrs = {k: v for k, v in old_attrs.items() if v is not None}
        # `attrs` is sent as in Alerta's UPDATE. A document that cannot be
        # sent, or that PostgreSQL refuses, fails here as it would there.
        row = self._fetchone("""
            SELECT attributes, attributes::text = (%(attrs)s::jsonb)::text AS same
              FROM alerts WHERE id=%(id)s
        """, {"id": id, "attrs": attrs})
        if row is not None and row.same:
            self.get_db().commit()  # Alerta's _updateone commits here
            return row.attributes
        return _orig_update_attributes(self, id, old_attrs, new_attrs)

    Backend.update_tags = _noecho_update_tags
    Backend.update_attributes = _noecho_update_attributes
    _record("noecho", (Backend, "update_tags"), (Backend, "update_attributes"))

# ----------------------------------------------------------------- savedq

if "savedq" in FEATURES:
    import hashlib
    from collections import OrderedDict

    from alerta.database.backends.postgres import queryparser as _qp

    _QP_BLOB = "346ff01a80afd08d907f9ac276127a2963dc7726"  # Alerta 9.1.0 (f4312727)
    SAVEDQ_ENTRIES = int(os.environ.get("ALERTA_FAST_SAVEDQ_ENTRIES", "256"))
    SAVEDQ_BYTES = int(os.environ.get("ALERTA_FAST_SAVEDQ_BYTES", "2048"))
    if SAVEDQ_ENTRIES < 1 or SAVEDQ_BYTES < 1:
        raise SystemExit("alerta_fast: ALERTA_FAST_SAVEDQ_ENTRIES and ALERTA_FAST_SAVEDQ_BYTES must be 1 or more")
    with open(_qp.__file__, "rb") as _file:
        _data = _file.read()
    if hashlib.sha1(b"blob %d\0" % len(_data) + _data).hexdigest() != _QP_BLOB:
        raise SystemExit("alerta_fast: savedq is written for the query parser of Alerta 9.1.0; the installed "
                         "alerta/database/backends/postgres/queryparser.py is another file")
    del _data
    _require(_qp.QueryParser, "parse")
    _orig_parse = _qp.QueryParser.parse
    _savedq = OrderedDict()  # (text, field) -> (condition, ((name, value), ...)); the last used at the end
    _savedq_lock = threading.Lock()
    _parse_lock = threading.Lock()  # one thread at a time in Alerta's parser
    savedq_stats = {"hit": 0, "miss": 0, "refused": 0, "not_kept": 0, "dropped": 0, "off": 0}
    savedq_state = {"on": True, "why_off": None}
    _SAVEDQ_FUNCTIONS = (("UnaryOperation", "__init__"), ("BinaryOperation", "__init__"), ("SearchTerm", "__init__"),
                         *((name, "to_sql") for name in ("SearchModifier", "SearchAnd", "SearchOr", "SearchNot",
                                                         "SearchTerm")))

    def _savedq_functions():
        """The parser's functions, as the module has them now."""
        return [_qp.__dict__.get("_next_param"),
                *(getattr(_qp.__dict__.get(owner), "__dict__", {}).get(name) for owner, name in _SAVEDQ_FUNCTIONS)]

    def _savedq_parts():
        """What a kept answer depends on, other than the two texts."""
        return [id(_qp.__dict__.get("query_expr")), *map(id, _savedq_functions())]

    def savedq_disable(why="savedq_disable() was called"):
        """Turns `savedq` off for this worker and forgets what it kept.
        For code that changes Alerta's parser; see the file header."""
        with _savedq_lock:
            if savedq_state["on"]:
                savedq_state.update(on=False, why_off=str(why)[:200])
                log.warning("alerta_fast: savedq is off: %s", savedq_state["why_off"])
            _savedq.clear()

    _file = os.path.realpath(_qp.__file__)
    _own = [f for f in [_orig_parse, *_savedq_functions()]
            if os.path.realpath(getattr(getattr(f, "__code__", None), "co_filename", "")) != _file]
    _stock = [_qp.query_expr, *_savedq_functions()]  # held, so that an id is not used again
    _stock_parts = _savedq_parts()

    def _savedq_parse(self, query, default_field=None):
        field = default_field or _qp.QueryParser.DEFAULT_FIELD
        if savedq_state["on"] and _savedq_parts() != _stock_parts:
            savedq_disable("the parser's grammar object or one of its functions was replaced")
        if not savedq_state["on"]:
            with _savedq_lock:
                savedq_stats["off"] += 1
            with _parse_lock:
                return _orig_parse(self, query, default_field)
        if (type(self) is not _qp.QueryParser
                or type(query) is not str or type(field) is not str
                # A character is 1 to 4 bytes: no encoding of a text that is too long.
                or len(query) + len(field) > SAVEDQ_BYTES
                or len(query.encode("utf-8", "surrogatepass"))
                + len(field.encode("utf-8", "surrogatepass")) > SAVEDQ_BYTES):
            with _savedq_lock:
                savedq_stats["not_kept"] += 1
            with _parse_lock:
                return _orig_parse(self, query, default_field)
        key = (query, field)

        def kept_answer():
            with _savedq_lock:
                kept = _savedq.get(key)
                if kept is not None:
                    _savedq.move_to_end(key)
                    savedq_stats["hit"] += 1
            return kept

        kept = kept_answer()
        if kept is not None:
            return kept[0], dict(kept[1])
        with _parse_lock:
            # Another thread parsed the same pair while this one waited.
            kept = kept_answer()
            if kept is not None:
                return kept[0], dict(kept[1])
            try:
                sql, params = _orig_parse(self, query, default_field)
            except BaseException:
                with _savedq_lock:
                    savedq_stats["refused"] += 1
                raise
            keep = (type(sql) is str and type(params) is dict
                    and all(type(name) is str and type(value) is str for name, value in params.items())
                    and _savedq_parts() == _stock_parts)
            with _savedq_lock:
                if keep and savedq_state["on"]:
                    savedq_stats["miss"] += 1
                    _savedq[key] = (sql, tuple(params.items()))
                    while len(_savedq) > SAVEDQ_ENTRIES:
                        _savedq.popitem(last=False)
                        savedq_stats["dropped"] += 1
                else:
                    savedq_stats["not_kept"] += 1
        return sql, params

    if _own:
        # The installation's own parser code was there first: it stays, and
        # nothing is put around it.
        savedq_disable("QueryParser.parse or one of the parser's functions is not Alerta's at start-up")
    else:
        _qp.QueryParser.parse = _savedq_parse
        _record("savedq", (_qp.QueryParser, "parse"))

# ------------------------------------------------------------------ nolog

if "nolog" in FEATURES:
    _require(Backend, "_log")
    _orig_log = Backend._log

    def _log(self, cursor, query, vars):
        if _pg.current_app.logger.isEnabledFor(logging.DEBUG):
            _orig_log(self, cursor, query, vars)

    Backend._log = _log
    _record("nolog", (Backend, "_log"))

# --------------------------------------------------------------- onecount

if "onecount" in FEATURES:
    _require(Backend, "get_counts_by_severity", "get_counts_by_status", "_fetchall")
    _orig_by = {"severity": Backend.get_counts_by_severity, "status": Backend.get_counts_by_status}

    def _counts(self, query, which):
        if query is None or not has_request_context():
            return _orig_by[which](self, query)
        # An application context can span multiple requests in a custom integration.
        cache = request.__dict__.setdefault("_alerta_fast_counts", {})
        key = (query.where, repr(query.vars))
        if key not in cache:
            select = f"""
                SELECT severity, status, COUNT(*) FROM alerts
                 WHERE {query.where}
                GROUP BY severity, status
            """
            both = {"severity": {}, "status": {}}
            for row in self._fetchall(select, query.vars):
                both["severity"][row.severity] = both["severity"].get(row.severity, 0) + row.count
                both["status"][row.status] = both["status"].get(row.status, 0) + row.count
            cache[key] = both
        return dict(cache[key][which])

    Backend.get_counts_by_severity = lambda self, query=None: _counts(self, query, "severity")
    Backend.get_counts_by_status = lambda self, query=None: _counts(self, query, "status")
    _record("onecount", (Backend, "get_counts_by_severity"), (Backend, "get_counts_by_status"))

# ------------------------------------------------------------- alertlinks

if "alertlinks" in FEATURES:
    import hashlib
    import re
    import urllib.parse
    from functools import wraps
    from types import CodeType, FunctionType

    from flask import Config, Flask, Request, current_app, has_request_context, request

    from alerta.models import alert as _alert_model, history as _history_model
    from alerta.utils import response as _response

    _original_url = _response.absolute_url
    _stdlib_join = urllib.parse.urljoin
    _simple_alert_path = re.compile(r"/alert/[A-Za-z0-9_-]+")
    _simple_http_base = re.compile(
        r"https?://[A-Za-z0-9-]+(?:[.][A-Za-z0-9-]+)*(?::[0-9]{1,5})?(?:/[A-Za-z0-9_~-]+)*/?"
    )
    _missing_prefix = object()

    def _stock_url_code():
        # File identity alone would accept a runtime replacement in this module.
        try:
            with open(_response.__file__, "rb") as source_file:
                source = source_file.read()
        except (OSError, TypeError):
            return None
        if hashlib.sha256(source).hexdigest() != "4560a19f3a7dce5c3db4555b4276fb7ab39a5cd8ad7612ded893facd79902b4c":
            return None
        code = compile(source, _response.__file__, "exec", dont_inherit=True)
        return next(c for c in code.co_consts if isinstance(c, CodeType) and c.co_name == "absolute_url")

    class _AlertPrefix(tuple):
        pass

    def _alert_link(path=""):
        if (type(path) is not str or not _simple_alert_path.fullmatch(path) or not has_request_context()
                or _original_url.__code__ is not _installed_code
                or _response.urljoin is not _stdlib_join or _stdlib_join.__code__ is not _join_code
                or _response.current_app is not current_app or _response.request is not request):
            return _original_url(path)

        req = request._get_current_object()
        application = current_app._get_current_object()
        if type(req) is not Request or type(application) is not Flask or type(application.config) is not Config:
            return _original_url(path)
        base = application.config.get("BASE_URL", _missing_prefix)
        if base is None or (type(base) is str and not base):
            try:
                base = req.url_root
            except Exception:
                return _response.urljoin("//", path[1:])  # stock falls back to base "/"
        if type(base) is not str:
            return _original_url(path)
        saved = req.__dict__.get("_alerta_fast_link_prefix", _missing_prefix)
        if type(saved) is _AlertPrefix and saved[0] == base:
            return saved[1] + path[7:]
        if (saved is not _missing_prefix and type(saved) is not _AlertPrefix) or not _simple_http_base.fullmatch(base):
            return _original_url(path)
        # Use the same join as the pinned helper on the first actual href.
        href = _response.urljoin(base + "/", path[1:])
        alert_id = path[7:]
        prefix = href[:-len(alert_id)]
        req.__dict__["_alerta_fast_link_prefix"] = _AlertPrefix((base, prefix))
        return href

    if (type(_original_url) is FunctionType and _original_url.__globals__ is vars(_response)
            and _original_url.__code__ == _stock_url_code() and _original_url.__defaults__ == ("",)
            and type(_stdlib_join) is FunctionType and _stdlib_join.__globals__ is vars(urllib.parse)
            and _stdlib_join.__code__.co_name == "urljoin"
            and _stdlib_join.__code__.co_filename == urllib.parse.__file__):
        _installed_code = _original_url.__code__
        _join_code = _stdlib_join.__code__
        _alert_link = wraps(_original_url)(_alert_link)
        for _model in (_alert_model, _history_model):
            if _model.absolute_url is _original_url:
                _model.absolute_url = _alert_link
                _record("alertlinks", (_model, "absolute_url"))

# -------------------------------------------------------------------- app

log.warning("alerta_fast patches: %s", ",".join(f for f in ALL if f in FEATURES) or "none")
app = alerta.app.create_app()

if "fastdates" in FEATURES:
    import hashlib
    from datetime import datetime
    from pathlib import Path
    from types import CodeType, FunctionType
    from weakref import ref
    from alerta.utils import format as _format

    def _install_fastdates(provider):
        provider_type, encoder, formatter = _format.AlertaJsonProvider, _format.CustomJSONEncoder, _format.DateTime
        if type(provider) is not provider_type or "dumps" in vars(provider):
            return False
        try:
            filename = _format.__file__
            source = Path(filename).read_bytes()
        except (OSError, TypeError):
            return False
        # Compare the live methods with the pinned file too: a plugin can
        # already have changed one without touching its installed source.
        if hashlib.sha256(source).hexdigest() != "428fca4ef83cd9e8009fabbae58e69cb8061f7b130f2232f86711b1ed892e6ee":
            return False
        compiled = compile(source, filename, "exec", dont_inherit=True)

        def stock(owner, name, method):
            if type(owner) is not type or owner.__name__ != name or owner.__module__ != _format.__name__:
                return False
            fn = getattr(owner, method, None)
            if type(fn) is not FunctionType or fn.__globals__ is not vars(_format) or method not in vars(owner):
                return False
            return any(fn.__code__ == code for cls in compiled.co_consts
                       if isinstance(cls, CodeType) and cls.co_name == name
                       for code in cls.co_consts if isinstance(code, CodeType) and code.co_name == method)

        if not (stock(provider_type, "AlertaJsonProvider", "dumps")
                and stock(encoder, "CustomJSONEncoder", "default") and stock(formatter, "DateTime", "iso8601")):
            return False
        dumps, default, iso = provider_type.dumps, encoder.default, formatter.iso8601
        # Keep an existing custom descriptor or another installation's target.
        if vars(provider_type).get("dumps") is not dumps:
            return False
        dumps_code, default_code, iso_code = dumps.__code__, default.__code__, iso.__code__
        json_dumps = _format.json.dumps
        if (type(json_dumps) is not FunctionType or json_dumps.__module__ != "json"
                or json_dumps.__globals__ is not vars(_format.json)):
            return False

        class FastEncoder(encoder):
            def default(self, value):
                if (type(value) is datetime and _format.datetime.datetime is datetime
                        and value.tzinfo is None and value.year >= 1000):
                    # Keep the stock imports and BSON precedence, including
                    # the error behavior of a site's custom module.
                    from alerta.models.alert import Alert, History  # noqa: F401
                    try:
                        from bson import ObjectId
                        if isinstance(value, ObjectId):
                            return str(value)
                    except ModuleNotFoundError:
                        pass
                    current_iso = _format.DateTime.iso8601
                    if _format.DateTime is formatter and current_iso is iso and iso.__code__ is iso_code:
                        return value.isoformat("T", "milliseconds") + "Z"
                    return current_iso(value)
                return super().default(value)

        def http_dumps(self, obj, **kwargs):
            if (dumps.__code__ is not dumps_code or _format.CustomJSONEncoder is not encoder
                    or encoder.default is not default or default.__code__ is not default_code
                    or _format.json.dumps is not json_dumps or "default" in kwargs or "cls" in kwargs):
                return dumps(self, obj, **kwargs)
            kwargs.setdefault("ensure_ascii", self.ensure_ascii)
            kwargs.setdefault("sort_keys", self.sort_keys)
            return _format.json.dumps(obj, **kwargs, cls=FastEncoder)

        target = ref(provider)

        class AppDumps:
            def __get__(self, instance, owner=None):
                method = http_dumps if instance is not None and instance is target() else dumps
                return method.__get__(instance, owner)

        provider_type.dumps = AppDumps()
        return True

    if _install_fastdates(app.json):
        _record("fastdates", (_format.AlertaJsonProvider, "dumps"))
    else:
        log.warning("alerta_fast: fastdates skipped for a customized HTTP JSON provider or formatter")

# ------------------------------------------------------------------- page

if "page" in FEATURES:
    import json
    import re

    import alerta.settings as _settings
    from alerta.auth.decorators import permission as _permission
    from alerta.exceptions import NoCustomerMatch as _NoCustomerMatch
    from alerta.models.enums import Scope as _Scope
    from alerta.models.permission import Permission as _Permission
    from alerta.plugins.forwarder import Forwarder as _Forwarder
    from flask import current_app as _current_app
    from jwt import PyJWTError as _PyJWTError
    from psycopg2 import Error as _PgError
    from werkzeug.exceptions import NotFound as _NotFound

    _PAGE_PATH = "/management/fastpath"
    # Its own logger: savedq writes the reason of savedq_disable(), which can
    # be the site's own text, on "alerta.fast". Fixed codes only, here, and
    # only at the start (never in a request, where a log line carries the URL).
    _page_log = logging.getLogger("alerta.fast.page")
    _PAGE_OK = object()
    _PAGE_HEADER = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
    _PAGE_ANSWERS = {401: {"status": "error", "message": "authentication required"},
                     403: {"status": "error", "message": "forbidden"},
                     503: {"status": "error", "message": "unavailable"}}
    _PAGE_NOTE = ("Counts are of this worker since it started, and include only the paths that page "
                  "counts. No published number covers a server with page on. A hint is not a diagnosis.")
    _SAVEDQ_REASONS = {
        "savedq_disable() was called": "disabled_by_code",
        "the parser's grammar object or one of its functions was replaced": "parser_replaced",
        "QueryParser.parse or one of the parser's functions is not Alerta's at start-up": "parser_changed_at_start"}
    _SAVEDQ_COUNTS = ("hit", "miss", "refused", "not_kept", "dropped", "off")
    _page_lock = threading.Lock()
    _page_worker = {}

    def _page_savedq():
        """The six counters of this file, each a count or None. The mapping
        can be changed by a site; its other entries are not read."""
        stats = savedq_stats if type(savedq_stats) is dict else {}
        values = {name: stats.get(name) for name in _SAVEDQ_COUNTS}
        return {name: value if type(value) is int and value >= 0 else None for name, value in values.items()}

    def _page_start():
        """This worker's identity and counters; again in a forked child, which
        shares neither with its parent."""
        global _page_lock
        _page_lock = threading.Lock()
        _page_worker.update(
            id=os.urandom(8).hex(), start=time.monotonic(),
            savedq=_page_savedq() if "savedq" in FEATURES else {},
            counts={"reuse": {"opened": 0, "kept": 0, "replaced": 0},
                    "reuse_own_auth": {"opened": 0, "kept": 0, "replaced": 0},
                    "page_own": {"undecided": 0, "failed": 0},
                    "noecho": {"tags_written": 0, "tags_left_out": 0,
                               "attributes_written": 0, "attributes_left_out": 0}})

    def _page_count(group, key):
        with _page_lock:
            _page_worker["counts"][group][key] += 1

    def _page_unsafe():
        """Why the configuration does not allow the route, or None."""
        if not app.config.get("AUTH_REQUIRED"):
            return "auth_required_off"
        key = app.config.get("SECRET_KEY")
        if not isinstance(key, str) or not key.strip() or key in ("changeme", _settings.SECRET_KEY):
            return "secret_key"
        return None

    def _page_refused():
        why = _page_unsafe()
        if why is None and "alerta_fast_page" in app.view_functions:
            why = "path_taken"
        if why is None:
            try:
                app.url_map.bind("localhost").match(_PAGE_PATH, method="GET")
                why = "path_taken"
            except _NotFound:
                pass
            except Exception:  # another method, or a redirect: the path is a site's
                why = "path_taken"
        return why

    def _page_answer(code, body):
        answer = _current_app.response_class(json.dumps(body, sort_keys=True), status=code,
                                             mimetype="application/json")
        names = ["Authorization", "X-API-Key", "Cookie"]
        for option in ("AUTH_PROXY_USER_HEADER", "AUTH_PROXY_ROLES_HEADER"):
            name = _current_app.config.get(option)
            if isinstance(name, str) and _PAGE_HEADER.fullmatch(name):
                names.append(name)
        answer.headers["Cache-Control"] = "private, no-store"
        answer.headers["Vary"] = ", ".join(names)
        answer.headers["X-Content-Type-Options"] = "nosniff"
        return answer

    # Alerta's own decorator decides, around a function that does nothing, so
    # no count, probe or cached answer can run inside it.
    _page_authorize = _permission(_Scope.admin_management)(lambda: _PAGE_OK)

    def _page_no_tenant_evidence():
        """With CUSTOMER_VIEWS on: is there anything in the request that
        Alerta could take as an API key or as Hawk? More than Alerta takes,
        so it does not depend on which credential Alerta takes first."""
        sent = request.headers.get("Authorization", "")
        return bool(_current_app.config.get("CUSTOMER_VIEWS")) and (
            sent.lstrip().lower().startswith(("key", "hawk")) or "X-API-Key" in request.headers
            or "api-key" in request.args)

    def _page_all_customers(login):
        """With CUSTOMER_VIEWS on: does Alerta's own lookup give this login
        all customers?"""
        if not _current_app.config.get("CUSTOMER_VIEWS"):
            return True
        try:
            return alerta.app.db.get_customers_by_match(login, matches=[]) == "*"
        except _NoCustomerMatch:
            return False

    def _page_admin():
        """Did Alerta's check end with an identity of the whole installation?
        Some of its paths call the function without one (AUTH_REQUIRED off,
        ALLOW_READONLY, the App Engine cron header)."""
        login, customers, scopes = g.get("login"), g.get("customers"), g.get("scopes")
        return (isinstance(login, str) and bool(login.strip())
                and type(customers) is list and not customers
                and isinstance(scopes, (list, tuple)) and bool(scopes)
                and all(isinstance(scope, str) for scope in scopes)
                and _Permission.is_in_scope(_Scope.admin_management, list(scopes))
                and _page_all_customers(login))

    def _page_decide():
        for name in ("login", "user_id", "customers", "scopes"):
            g.pop(name, None)  # an application context that is held open keeps the last caller
        try:
            g._alerta_fast_page = True  # the connection that this check uses is counted apart
            proxy = _current_app.config.get("AUTH_PROXY_USER_HEADER")
            if (_current_app.config.get("AUTH_PROXY") and isinstance(proxy, str) and proxy in request.headers
                    and not request.headers[proxy].strip()):
                return 403  # Alerta takes a blank name as a user's, and users made by it have a blank email
            if _page_no_tenant_evidence():
                return 403
            return 200 if _page_authorize() is _PAGE_OK and _page_admin() else 403
        except Exception as e:
            # Alerta's connect() ends a failed connection with RuntimeError. Any other
            # fault is refused as a bad credential: the answer must not tell one
            # account from another.
            if isinstance(e, (_PgError, RuntimeError)):
                _page_count("page_own", "undecided")
                return 503
            return 403 if getattr(e, "code", None) == 403 else 401
        finally:
            g.pop("_alerta_fast_page", None)

    def _page_there(owner, attr, there):
        """Is the object still what Alerta gets? For the database class: also
        on the class of Alerta's own object, and not shadowed on it."""
        if owner is Backend:
            db = alerta.app.db
            return getattr(type(db), attr, None) is there and attr not in vars(db)
        return vars(owner).get(attr) is there

    def _page_states():
        states = {}
        for name in ALL:
            state, reason = "off", "not_named"
            if name in FEATURES:
                bound = [_page_there(owner, attr, there) for owner, attr, there in _expected.get(name, ())]
                if name == "page":
                    state, reason = "on", "registered"
                elif name == "nosentry":
                    state, reason = _nosentry_state
                elif name == "savedq" and not savedq_state["on"]:
                    why = savedq_state["why_off"]
                    state, reason = "off", _SAVEDQ_REASONS.get(why, "other") if type(why) is str else "other"
                elif not bound:
                    state, reason = "refused", "not_installed"
                elif not all(bound):
                    state, reason = "replaced", "binding_changed"
                elif name == "alertlinks" and len(bound) < 2:
                    state, reason = "partial", "some_targets_only"
                else:
                    state, reason = "on", "installed"
            states[name] = {"named": name in FEATURES, "state": state, "reason": reason}
        return states

    def _page_forwarder():
        plugins = app.config.get("PLUGINS")
        listed = isinstance(plugins, (list, tuple)) and "forwarder" in plugins
        # Alerta's plugin takes the environment first, as a text split at commas
        # (also when it is empty: then the plugin fails), and routing rules can
        # give it another configuration for each alert. Those are unknown here.
        plugins = alerta.app.plugins
        value = app.config.get("FWD_DESTINATIONS", [])
        if ("FWD_DESTINATIONS" in os.environ or plugins.rules is not None or type(value) not in (list, tuple)
                or type(plugins.plugins.get("forwarder")) is not _Forwarder):
            return listed, "unknown"
        return listed, "not_empty" if value else "confirmed_empty"

    def _page_body():
        with _page_lock:
            counts = {group: dict(values) for group, values in _page_worker["counts"].items()}
        listed, destinations = _page_forwarder()
        counters = {name: counts[name] for name in ("reuse", "reuse_own_auth", "noecho")
                    if name.split("_")[0] in FEATURES}
        counters["page_own"] = counts["page_own"]
        if "savedq" in FEATURES:
            base = _page_worker["savedq"]
            counters["savedq"] = {
                k: "unknown" if v is None or base[k] is None or v < base[k] else v - base[k]
                for k, v in _page_savedq().items()}
        hints = []
        if listed and destinations == "confirmed_empty" and "noecho" not in FEATURES:
            hints.append({"code": "forwarder_without_destination",
                          "text": "forwarder is listed and has no destination, and noecho is off: the tag and "
                                  "attribute writes of each receive change nothing. Measured for one fixed "
                                  "duplicate and the default plugins, see the report. A hypothesis here.",
                          "report": "docs/performance/2026-11-21-fastpath-bench.md"})
        return {"status": "ok", "schema": 1, "scope": "one worker", "worker": _page_worker["id"],
                "uptime_seconds": int(time.monotonic() - _page_worker["start"]), "note": _PAGE_NOTE,
                "patches": _page_states(), "counters": counters,
                "configuration": {"forwarder_listed": listed, "forwarder_destinations": destinations,
                                  "pooler": "unknown"},
                "database": "not read by this version", "hints": hints}

    def _page_view():
        if _page_unsafe() is not None:
            return _page_answer(403, _PAGE_ANSWERS[403])
        code = _page_decide()
        if code != 200:
            return _page_answer(code, _PAGE_ANSWERS[code])
        try:
            return _page_answer(200, _page_body())
        except Exception:
            _page_count("page_own", "failed")
            return _page_answer(503, _PAGE_ANSWERS[503])

    def _page_install():
        """The counting wrappers, on targets that this file put there and that
        are still there."""
        def rebind(name, owner, attr, wrapper):
            _expected[name] = [(o, a, wrapper) if (o, a) == (owner, attr) else (o, a, there)
                               for o, a, there in _expected[name]]
            setattr(owner, attr, wrapper)

        def present(name, owner, attr):
            return any(o is owner and a == attr and vars(o).get(a) is there
                       for o, a, there in _expected.get(name, ()))

        if present("reuse", Backend, "get_db"):
            get_db = Backend.get_db

            def counted_get_db(self):
                if "db" in g:
                    return get_db(self)
                before = getattr(_local, "conn", None)
                if before is not None and _local.pid != os.getpid():
                    before = None
                conn = get_db(self)
                _page_count("reuse_own_auth" if g.get("_alerta_fast_page") else "reuse",
                            "kept" if conn is before else ("replaced" if before is not None else "opened"))
                return conn

            rebind("reuse", Backend, "get_db", counted_get_db)

        if present("noecho", Backend, "update_tags") and present("noecho", Backend, "update_attributes"):
            # One mark for each call that is running, in the thread that runs
            # it: nested calls and other threads do not see it.
            frames = threading.local()

            def wrap(attr, original_name, what):
                patched, original = vars(Backend)[attr], globals()[original_name]

                def marked(*args, **kwargs):  # Alerta's own update ran
                    stack = getattr(frames, what, None)
                    if stack:
                        stack[-1] = True
                    return original(*args, **kwargs)

                def counted(*args, **kwargs):
                    stack = frames.__dict__.setdefault(what, [])
                    stack.append(False)
                    done = False
                    try:
                        result = patched(*args, **kwargs)
                        done = True
                        return result
                    finally:
                        ran = stack.pop()
                        if done:
                            _page_count("noecho", f"{what}_{'written' if ran else 'left_out'}")

                globals()[original_name] = marked
                rebind("noecho", Backend, attr, counted)

            wrap("update_tags", "_orig_update_tags", "tags")
            wrap("update_attributes", "_orig_update_attributes", "attributes")

        app.add_url_rule(_PAGE_PATH, endpoint="alerta_fast_page", view_func=_page_view, methods=["GET"],
                         provide_automatic_options=False)

    _page_why = _page_refused()
    if _page_why is not None:
        _page_log.warning("alerta_fast: page is not registered: %s", _page_why)
    else:
        _page_start()
        os.register_at_fork(after_in_child=_page_start)
        _page_install()
