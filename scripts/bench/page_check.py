#!/usr/bin/env python3
"""Check of alerta_fast.py's opt-in `page` patch: GET /management/fastpath.
Run with the reference Alerta environment's Python, DATABASE_URL set to an
empty database and PAGE_BASE_DIR set to a directory that holds the add-on
as it was before `page` (blob a8ea4730):

    <venv>/bin/python -I scripts/bench/page_check.py <result.json>

Each part runs in new processes; PAGE_ADDON_DIR checks the add-on of
another directory (the workflow uses it for changed copies, which must
fail).

off      Three settings without `page` (safe; safe,hot,noecho,savedq; all
         patches but page) in this add-on and in the base blob. Every function of the module (and
         every attribute that a patch puts on Alerta's classes) has the
         same code in both, compared by co_code, names and constants, so
         line numbers do not matter. The only new function is `_record`.
         Four requests (the alert list, the count, the route list and a
         missing route) have byte-equal answers, and the route is absent.
         Two differences are taken out first: the order of the methods in
         the route list (Alerta joins a set) and the 404 body (request id).
refuse   AUTH_REQUIRED off; SECRET_KEY empty; SECRET_KEY = Alerta's
         default; a route that already has the path. Each: the route is
         not registered, none of the counting wrappers is installed, one
         log line with a fixed code is on "alerta.fast.page", and Alerta
         serves /alerts. A configuration that becomes unsafe after the
         start refuses the next request.
matrix   Authorization: no credential, unknown key, malformed and wrong
         Basic, malformed, expired, wrong-signature, wrong-audience and
         no-login JWT, a JWT bound to a customer, bad Hawk, the App Engine
         cron headers, ALLOW_READONLY with ["read"] and with ["admin"],
         read, write, admin:management and admin keys, a customer-bound
         admin key, an admin JWT, Hawk, AuthProxy, and an application
         context that is held open with a stale identity. Every refusal:
         fixed status and body, the page function is not called, and the
         credential's text is in no body or header, and nothing is written
         on "alerta.fast.page" during a request. Headers on 200, 401 and
         403. HEAD is refused as GET; POST and OPTIONS are Alerta's 405.
         The hint for a forwarder without a destination is there. A
         database fault during the check, and a fault while the page is
         made: 503, the fixed body, counted, nothing of the fault shown.
tenant   CUSTOMER_VIEWS on. Keys (all refused, as Hawk), JWTs (no claim, [], bound, null and wrong
         types), Hawk, Basic and AuthProxy, for logins that Alerta's lookup
         gives all customers, one customer and none; a database fault in
         that lookup; a lookup that gives a list.
counters reuse (opened, kept, replaced, and the route's own authentication
         apart), noecho (tags and attributes, written and left out, with
         nested calls, an exception, and 8 threads while the route is
         read), savedq, a refusal in a held-open context, a fork.
states   the state and reason of every patch, and a binding that was
         replaced after the start; the answer has exactly the nested shape
         of the template, also with a site's entries in savedq_stats, and
         every value is a boolean, an integer, the worker's id or a text
         of a fixed set. Canary texts in DATABASE_URL, in a
         forwarder destination, in an alert and in a search are nowhere in
         the answer. The site's own text given to savedq_disable() is on
         the logger "alerta.fast" (as before this patch) and not on
         "alerta.fast.page".

Exit status 1 on any failure.
"""

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ADDON = Path(os.environ.get("PAGE_ADDON_DIR") or HERE)
BASE = os.environ.get("PAGE_BASE_DIR")
GOOD_KEY = "page-check-signing-key-0123456789"
CANARY = "pagecanary"
PATH = "/management/fastpath"
FULL = "safe,hot,noecho,savedq,alertlinks,fastdates,page"
COUNT_FLAGS = "reuse,nolog,onecount,nosentry,noecho,savedq,page"

PATCHES = ("reuse", "nolog", "onecount", "nosentry", "hot", "noecho", "savedq", "alertlinks", "fastdates", "page")
COUNTERS = {"reuse": ("opened", "kept", "replaced"), "reuse_own_auth": ("opened", "kept", "replaced"),
            "page_own": ("undecided", "failed"),
            "noecho": ("tags_written", "tags_left_out", "attributes_written", "attributes_left_out"),
            "savedq": ("hit", "miss", "refused", "not_kept", "dropped", "off")}


def shape(value):
    """The answer with each value replaced by the name of its type."""
    if isinstance(value, dict):
        return {k: shape(v) for k, v in value.items()}
    return [shape(v) for v in value] if isinstance(value, list) else type(value).__name__


def wanted_shape(groups, hints):
    """The whole of the answer, every level, with the counters of `groups`."""
    return {"status": "str", "schema": "int", "scope": "str", "worker": "str", "uptime_seconds": "int", "note": "str",
            "patches": {p: {"named": "bool", "state": "str", "reason": "str"} for p in PATCHES},
            "counters": {group: dict.fromkeys(COUNTERS[group], "int") for group in groups},
            "configuration": {"forwarder_listed": "bool", "forwarder_destinations": "str", "pooler": "str"},
            "database": "str", "hints": [{"code": "str", "text": "str", "report": "str"}] * hints}


def child_main(mode, addon, out):
    sys.path.insert(0, addon)
    globals()["mode_" + mode](out)


# Every text that the answer may hold, written here and not read from the add-on.
TEXTS = {
    "ok", "one worker", "unknown", "not read by this version", "confirmed_empty", "not_empty",
    "on", "off", "refused", "replaced", "partial", "not_applicable",
    "not_named", "registered", "applied_at_start", "sentry_dsn_set", "imported_before", "disabled_by_code",
    "parser_replaced", "parser_changed_at_start", "other", "not_installed", "binding_changed", "some_targets_only",
    "installed", "forwarder_without_destination", "docs/performance/2026-11-21-fastpath-bench.md",
    "Counts are of this worker since it started, and include only the paths that page counts. No published number "
    "covers a server with page on. A hint is not a diagnosis.",
    "forwarder is listed and has no destination, and noecho is off: the tag and attribute writes of each receive "
    "change nothing. Measured for one fixed duplicate and the default plugins, see the report. A hypothesis here."}


def bad_values(value, key=None):
    """The values that are not a boolean, an integer, the worker's id or a text of TEXTS."""
    if isinstance(value, dict):
        return [b for k, v in value.items() for b in bad_values(v, k)]
    if isinstance(value, list):
        return [b for v in value for b in bad_values(v, key)]
    if type(value) in (bool, int) or (type(value) is str and value in TEXTS):
        return []
    if key == "worker" and type(value) is str and len(value) == 16 and set(value) <= set("0123456789abcdef"):
        return []
    return [f"{key}: {value!r}"]


# ------------------------------------------------------------------ off

def code_id(code):
    def plain(c):  # a frozenset's repr depends on the process
        return repr(sorted(map(repr, c))) if isinstance(c, frozenset) else repr(c)
    consts = [code_id(c) if hasattr(c, "co_code") else plain(c) for c in code.co_consts]
    return [code.co_code.hex(), code.co_names, code.co_varnames, code.co_freevars, code.co_argcount, consts]


def digest(fn):
    return hashlib.sha256(json.dumps(code_id(fn.__code__)).encode()).hexdigest()


def mode_off(out):
    import types
    import alerta_fast as af
    from alerta.database.backends.postgres import base as pg
    from alerta.models import alert as alert_model, history as history_model, metrics
    from alerta.utils import format as fmt
    functions = {n: digest(f) for n, f in vars(af).items() if isinstance(f, types.FunctionType)
                 and f.__globals__ is vars(af)}
    bindings = {}
    for owner, name, attrs in ((pg.Backend, "Backend", ("get_db", "teardown_db", "update_key_last_used", "update_tags",
                                                        "update_attributes", "_log", "get_counts_by_severity",
                                                        "get_counts_by_status")),
                               (metrics.Timer, "Timer", ("stop_timer",)), (metrics.Counter, "Counter", ("inc",)),
                               (alert_model, "alert", ("absolute_url",)), (history_model, "history", ("absolute_url",)),
                               (fmt.AlertaJsonProvider, "AlertaJsonProvider", ("dumps",))):
        for attr in attrs:
            fn = vars(owner)[attr]
            bindings[f"{name}.{attr}"] = [digest(fn) if isinstance(fn, types.FunctionType) else type(fn).__name__,
                                          getattr(fn, "__globals__", None) is vars(af)]
    client = af.app.test_client()
    if os.environ.get("PAGE_SEED"):
        for n in range(5):
            r = client.post("/alert", json={"resource": f"off{n}", "event": "PageCheck", "environment": "Production",
                                            "severity": "minor", "service": ["check"], "value": str(n)})
            if r.status_code != 201:
                raise SystemExit(f"seed: {r.status_code}")
    answers = []
    for path in ("/alerts?sort-by=resource&page-size=5", "/alerts/count", "/", PATH):
        r = client.get(path, headers={"Accept-Encoding": "identity"})
        body = r.get_data()
        if path == PATH:  # the 404 body has a request id
            body = b""
        if path == "/":  # Alerta joins a set of methods: their order is the process's
            links = json.loads(body)
            for link in links["links"]:
                link["method"] = ",".join(sorted(link["method"].split(",")))
            body = json.dumps(links, sort_keys=True).encode()
        answers.append([path, r.status_code, r.content_type, hashlib.sha256(body).hexdigest()])
    Path(out).write_text(json.dumps({"functions": functions, "bindings": bindings, "answers": answers,
                                     "route": any(r.rule == PATH for r in af.app.url_map.iter_rules())}))


# --------------------------------------------------------------- helpers

class Log:
    """What one logger itself was given, in full (not what its children pass up)."""

    def __init__(self, name):
        import logging
        self.lines = []
        handler = logging.Handler()
        handler.emit = lambda r: r.name == name and self.lines.append(
            r.getMessage() + (str(r.exc_info) if r.exc_info else ""))
        logging.getLogger(name).addHandler(handler)


# ---------------------------------------------------------------- refuse

def mode_refuse(out):
    import alerta.app as alerta_app
    real, log = alerta_app.create_app, []

    # Alerta's own start (dictConfig) drops handlers that were there before.
    def create_app(*a, **k):
        app = real(*a, **k)
        if os.environ.get("PAGE_TAKEN"):
            app.add_url_rule("/management/<name>", endpoint="somebody_else", view_func=lambda name: "theirs")
        log.append(Log("alerta.fast.page"))
        return app

    alerta_app.create_app = create_app
    import alerta_fast as af
    log = log[0]
    problems = []
    mine = [r for r in af.app.url_map.iter_rules() if r.rule == PATH]
    if mine:
        problems.append(f"{len(mine)} rules for the path")
    if "alerta_fast_page" in af.app.view_functions:
        problems.append("the route is registered")
    if af.Backend.get_db is not af._get_db or "counted" in af.Backend.update_tags.__name__:
        problems.append("a counting wrapper is installed")
    if af._page_worker:
        problems.append("the counters were started")
    if len(log.lines) != 1 or os.environ["PAGE_WHY"] not in log.lines[0] or GOOD_KEY in log.lines[0]:
        problems.append(f"log {log.lines}")
    client = af.app.test_client()
    if client.get("/alerts").status_code not in (200, 401):
        problems.append("Alerta does not serve /alerts")
    Path(out).write_text(json.dumps({"problems": problems, "log": log.lines}))


# ---------------------------------------------------------------- matrix

def mode_matrix(out):
    import time
    import jwt
    import alerta_fast as af
    from alerta.app import db  # noqa: F401
    from alerta.models.key import ApiKey
    log = Log("alerta.fast.page")
    app, client, problems, seen = af.app, af.app.test_client(), [], []
    calls = []
    real_body = af._page_body

    def body():
        calls.append(1)
        return real_body()

    af._page_body = body
    with app.app_context():
        def make(user, scopes, customer=None):
            key = ApiKey(user=user, scopes=scopes, text="page check", customer=customer)
            key.create()
            return key.key
        read, write = make("u-read", ["read"]), make("u-write", ["write"])
        manage, admin = make("u-manage", ["admin:management"]), make("u-admin", ["admin"])
        bound = make("u-bound", ["admin"], customer="acme")
        nologin = make("", ["admin"])
        from alerta.auth.utils import generate_password_hash
        from alerta.models.user import User
        User(name="basic", login="basic@page.test", password=generate_password_hash(CANARY + "-pw"),
             email="basic@page.test", roles=["admin"], text="page check").create()
        # Users made by AuthProxy's sign-up all have the email "", which is unique:
        # this one is made here with an email of its own.
        User(name="proxyuser", login="proxyuser", password="", email="proxyuser@page.test", roles=["user"],
             text="page check").create()

    def token(key=GOOD_KEY, **claims):
        body_ = {"iss": "http://localhost/", "sub": "s-1", "aud": "http://localhost/", "exp": int(time.time()) + 600,
                 "preferred_username": "jwt-admin", "scope": "admin"}
        body_.update(claims)
        return jwt.encode({k: v for k, v in body_.items() if v is not None}, key=key, algorithm="HS256")

    def hawk(secret):
        from mohawk import Sender
        sender = Sender({"id": "hawk-id", "key": secret, "algorithm": "sha256"},
                        "http://localhost" + PATH, "GET", content="", content_type="text/plain")
        return {"Authorization": sender.request_header, "Content-Type": "text/plain"}

    basic = base64.b64encode(b"nobody:wrong" + CANARY.encode()).decode()
    cases = [
        ("no credential", {}, 401), ("unknown key", {"X-API-Key": CANARY + "key"}, 401),
        ("malformed Basic", {"Authorization": "Basic %%%" + CANARY}, 401),
        ("wrong Basic", {"Authorization": "Basic " + basic}, 401),
        ("malformed JWT", {"Authorization": "Bearer " + CANARY}, 401),
        ("expired JWT", {"Authorization": "Bearer " + token(exp=int(time.time()) - 60)}, 401),
        ("wrong signature", {"Authorization": "Bearer " + token(key="another-key-another-key-another!")}, 401),
        ("wrong audience", {"Authorization": "Bearer " + token(aud="http://elsewhere/")}, 401),
        ("JWT without a login", {"Authorization": "Bearer " + token(preferred_username=None)}, 403),
        ("JWT bound to a customer", {"Authorization": "Bearer " + token(customers=["acme"])}, 403),
        ("JWT with read scope", {"Authorization": "Bearer " + token(scope="read")}, 403),
        ("bad Hawk", hawk("not-" + CANARY), 401),
        ("App Engine cron headers", {"X-Appengine-Cron": "true", "X-Forwarded-For": "0.1.0.1"}, 403),
        ("read key", {"X-API-Key": read}, 403), ("write key", {"X-API-Key": write}, 403),
        ("customer-bound admin key", {"X-API-Key": bound}, 403),
        ("key without a login", {"X-API-Key": nologin}, 403),
        ("admin:management key", {"X-API-Key": manage}, 200), ("admin key", {"X-API-Key": admin}, 200),
        ("admin JWT", {"Authorization": "Bearer " + token()}, 200),
        ("admin JWT, explicit empty customers", {"Authorization": "Bearer " + token(customers=[])}, 200),
        ("Hawk", hawk(os.environ["HAWK_SECRET"]), 200),
        ("AuthProxy", {"X-Proxy-User": "proxyadmin", "X-Proxy-Roles": "admin"}, 200),
        ("AuthProxy, an ordinary user", {"X-Proxy-User": "proxyuser", "X-Proxy-Roles": "user"}, 403),
        ("AuthProxy, blank header", {"X-Proxy-User": "", "X-Proxy-Roles": "admin"}, 403),
        ("Basic, an admin", {"Authorization": "Basic " + base64.b64encode(
            f"basic@page.test:{CANARY}-pw".encode()).decode()}, 200),
        ("Basic, an unknown user", {"Authorization": "Basic " + base64.b64encode(b"x@page.test:y").decode()}, 401),
    ]
    credentials = (CANARY, read, write, bound, manage, admin, nologin)
    fixed = af._PAGE_ANSWERS

    def check(name, headers, wanted, method="GET"):
        before = len(calls)
        r = client.open(PATH, method=method, headers=headers)
        text = r.get_data(as_text=True)
        hit = len(calls) - before
        if r.status_code != wanted:
            problems.append(f"{name} {method}: {r.status_code}, wanted {wanted}")
        if wanted == 200 and (hit != 1 or (method == "GET" and r.get_json()["status"] != "ok")):
            problems.append(f"{name}: page function ran {hit} times")
        if wanted != 200 and hit:
            problems.append(f"{name}: the page function ran")
        if wanted != 200 and method == "GET" and r.get_json() != fixed[wanted]:
            problems.append(f"{name}: body {text[:80]}")
        if r.headers.get("Cache-Control") != "private, no-store":
            problems.append(f"{name}: Cache-Control {r.headers.get('Cache-Control')}")
        for part in ("Authorization", "X-API-Key", "Cookie", "X-Proxy-User", "X-Proxy-Roles"):
            if part.lower() not in ", ".join(r.headers.getlist("Vary")).lower():
                problems.append(f"{name}: Vary without {part}")
        if "WWW-Authenticate" in r.headers:
            problems.append(f"{name}: WWW-Authenticate")
        everything = text + str(list(r.headers))
        for secret in credentials + (CANARY,):
            if secret and secret in everything:
                problems.append(f"{name}: a credential is in the answer")
        seen.append([name, method, r.status_code])

    for name, headers, wanted in cases:
        check(name, headers, wanted)
        if name != "Hawk":  # its signature covers the method
            check(name + " (HEAD)", headers, wanted, "HEAD")
    for scopes in (["read"], ["admin"]):  # ALLOW_READONLY
        app.config.update(ALLOW_READONLY=True, READONLY_SCOPES=scopes)
        check(f"ALLOW_READONLY {scopes}", {}, 403)
    app.config.update(ALLOW_READONLY=False)
    from flask import g
    with app.app_context():  # held open: a previous caller's identity in g
        g.login, g.user_id, g.customers, g.scopes = "stale-admin", "u", [], ["admin"]
        check("stale identity in a held context", {}, 401)
        # The cron path calls the function without an identity of its own.
        check("stale identity, App Engine cron headers", {"X-Appengine-Cron": "true", "X-Forwarded-For": "0.1.0.1"}, 403)
    r = client.get(PATH, query_string={"api-key": read})
    if r.status_code != 403 or r.get_json() != fixed[403]:
        problems.append(f"read key in the query: {r.status_code}")
    if client.post(PATH, headers={"X-API-Key": admin}).status_code != 405:
        problems.append("POST is not 405")
    hints = client.get(PATH, headers={"X-API-Key": admin}).get_json()["hints"]
    if [h["code"] for h in hints] != ["forwarder_without_destination"]:
        problems.append(f"hints {hints}")
    good = client.get(PATH, headers={"X-API-Key": admin}).get_json()
    if bad_values(good):
        problems.append(f"values outside the list: {bad_values(good)}")
    if shape(good) != wanted_shape(("reuse", "reuse_own_auth", "page_own"), 1):
        problems.append(f"shape {shape(good)}")

    # The hint is for a confirmed empty list only.
    def destinations(name, wanted):
        body = client.get(PATH, headers={"X-API-Key": admin}).get_json()
        got = (body["configuration"]["forwarder_destinations"], len(body["hints"]))
        if got != (wanted, 1 if wanted == "confirmed_empty" else 0) or bad_values(body):
            problems.append(f"forwarder, {name}: {got}")

    destinations("no variable, empty list", "confirmed_empty")
    for value in ("", "[]", CANARY, "a,b"):
        os.environ["FWD_DESTINATIONS"] = value
        destinations(f"the variable is {value!r}", "unknown")
    del os.environ["FWD_DESTINATIONS"]
    stock = app.config["FWD_DESTINATIONS"]
    for value, wanted in ((None, "unknown"), ("", "unknown"), ({}, "unknown"), ((), "confirmed_empty"),
                          ([("http://127.0.0.1:9/" + CANARY, {}, [])], "not_empty")):
        app.config["FWD_DESTINATIONS"] = value
        destinations(f"the configuration is {value!r}", wanted)
    app.config["FWD_DESTINATIONS"] = stock
    from alerta.app import plugins
    plugins.rules = lambda alert, plugins_, config: (plugins_.values(), {"FWD_DESTINATIONS": []})
    destinations("routing rules", "unknown")
    plugins.rules = None
    forwarder = plugins.plugins.pop("forwarder")
    destinations("forwarder listed and not loaded", "unknown")
    plugins.plugins["forwarder"] = forwarder
    # Faults. Their text has the canary; check() looks for it in the answer.
    import psycopg2
    counts = good["counters"]["page_own"]

    def own():
        return client.get(PATH, headers={"X-API-Key": admin}).get_json()["counters"]["page_own"]

    def boom(error):
        def raises(*a, **k):
            raise error
        return raises

    for name, error in (("database fault", psycopg2.OperationalError(CANARY)),
                        ("no connection", RuntimeError(CANARY))):
        get_key, af.Backend.get_key = af.Backend.get_key, boom(error)
        try:
            check(name, {"X-API-Key": admin}, 503)
        finally:
            af.Backend.get_key = get_key
        now = own()
        if now != {**counts, "undecided": counts["undecided"] + 1}:
            problems.append(f"{name}: counters {counts} to {now}")
        counts = now
    counting, af._page_body = af._page_body, boom(ValueError(CANARY))
    try:
        check("page fault", {"X-API-Key": admin}, 503)
    finally:
        af._page_body = counting
    if own() != {**counts, "failed": counts["failed"] + 1}:
        problems.append("page fault: not counted")
    if client.open(PATH, method="OPTIONS").status_code != 405:
        problems.append("OPTIONS is not 405")
    # The configuration becomes unsafe after the start.
    for option, value in (("AUTH_REQUIRED", False), ("SECRET_KEY", "changeme"), ("SECRET_KEY", "")):
        good, app.config[option] = app.config[option], value
        check(f"unsafe later: {option}={value!r}", {"X-API-Key": admin}, 403)
        app.config[option] = good
    if log.lines:  # nothing is logged during a request
        problems.append(f"log lines: {log.lines}")
    Path(out).write_text(json.dumps({"problems": problems, "cases": len(seen), "log": log.lines}))


# ---------------------------------------------------------------- tenant

def mode_tenant(out):
    import time
    import jwt
    import psycopg2
    import alerta_fast as af
    from alerta.auth.utils import generate_password_hash
    from alerta.models.customer import Customer
    from alerta.models.key import ApiKey
    from alerta.models.user import User
    app, client, problems, calls = af.app, af.app.test_client(), [], []
    real_body = af._page_body

    def body():
        calls.append(1)
        return real_body()

    af._page_body = body
    if app.config["CUSTOMER_VIEWS"] is not True or "proxyadmin" not in app.config["ADMIN_USERS"]:
        problems.append("customer views are not on")

    def key(user, customer=None):
        made = ApiKey(user=user, scopes=["admin"], text="page check", customer=customer)
        made.create()
        return {"X-API-Key": made.key}

    def basic(login):
        return {"Authorization": "Basic " + base64.b64encode(f"{login}:{CANARY}-pw".encode()).decode()}

    def bearer(login, **claims):
        return {"Authorization": "Bearer " + jwt.encode(
            {"iss": "http://localhost/", "sub": "s", "aud": "http://localhost/", "exp": int(time.time()) + 600,
             "preferred_username": login, "scope": "admin", **claims}, key=GOOD_KEY, algorithm="HS256")}

    def hawk():
        from mohawk import Sender
        sender = Sender({"id": "hawk-id", "key": os.environ["HAWK_SECRET"], "algorithm": "sha256"},
                        "http://localhost" + PATH, "GET", content="", content_type="text/plain")
        return {"Authorization": sender.request_header, "Content-Type": "text/plain"}

    def proxy(login):
        return {"X-Proxy-User": login, "X-Proxy-Roles": "admin"}

    every, bound, none = "t-all@page.test", "t-acme@page.test", "t-none@page.test"
    with app.app_context():
        for match, customer in ((every, "*"), (bound, "acme")):
            Customer(match=match, customer=customer).create()
        for login in (every, bound, none):
            User(name=login, login=login, password=generate_password_hash(CANARY + "-pw"), email=login,
                 roles=["admin"], text="page check").create()
        cases = [
            ("key of an admin user", key("proxyadmin"), 403), ("key, a user with '*'", key(every), 403),
            ("key with no customer, a bound user", key(bound), 403),
            ("key with no customer, a user with no entry", key(none), 403),
            ("key with a customer, an admin user", key("proxyadmin", "acme"), 403),
            ("unknown key", {"X-API-Key": CANARY}, 403), ("blank key header", {"X-API-Key": ""}, 403),
            ("Authorization: Key", {"Authorization": "Key " + key("proxyadmin")["X-API-Key"]}, 403),
            ("a key and a good token", {**key(bound), **bearer("proxyadmin")}, 403),
            ("key with no customer, an empty customer text", key(none, ""), 403)]
    for login, allowed in (("proxyadmin", True), (every, True), (bound, False), (none, False)):
        wanted = 200 if allowed else 403
        cases += [(f"JWT {login}, no claim", bearer(login), wanted),
                  (f"JWT {login}, customers []", bearer(login, customers=[]), wanted),
                  (f"JWT {login}, customers ['acme']", bearer(login, customers=["acme"]), 403),
                  (f"JWT {login}, customer 'acme'", bearer(login, customer="acme"), 403),
                  (f"JWT {login}, customer null", bearer(login, customer=None), 403),
                  (f"JWT {login}, customers null", bearer(login, customers=None), 403),
                  (f"JWT {login}, customers ''", bearer(login, customers=""), 403)]
    cases += [("Hawk", hawk(), 403), ("Basic, '*'", basic(every), 200), ("Basic, bound", basic(bound), 403),
              ("Basic, no entry", basic(none), 403), ("AuthProxy, admin user", proxy("proxyadmin"), 200),
              ("AuthProxy, '*'", proxy(every), 200), ("AuthProxy, bound", proxy(bound), 403),
              ("AuthProxy, no entry", proxy(none), 403)]

    def check(name, headers, wanted):
        before = len(calls)
        r = client.get(PATH, headers=headers)
        if r.status_code != wanted:
            problems.append(f"{name}: {r.status_code}, wanted {wanted}")
        if (len(calls) - before) != (1 if wanted == 200 else 0):
            problems.append(f"{name}: the page function ran {len(calls) - before} times")
        if wanted != 200 and r.get_json() != af._PAGE_ANSWERS[wanted]:
            problems.append(f"{name}: body {r.get_data(as_text=True)[:80]}")
        if r.headers.get("Cache-Control") != "private, no-store" or CANARY in r.get_data(as_text=True):
            problems.append(f"{name}: header or canary")

    for case in cases:
        check(*case)
    with app.app_context():
        in_query = key("proxyadmin")["X-API-Key"]
    if client.get(PATH, query_string={"api-key": in_query}).status_code != 403:
        problems.append("a key in the query")
    if client.get(PATH, query_string={"api-key": ""}, headers=basic(every)).status_code != 403:
        problems.append("a blank key in the query")
    if client.get(PATH).status_code != 401:
        problems.append("no credential")
    lookup, admin = af.Backend.get_customers_by_match, bearer("proxyadmin")

    def broken(*a, **k):
        raise psycopg2.OperationalError(CANARY)
    af.Backend.get_customers_by_match = broken
    check("database fault in the lookup", admin, 503)
    # A list that holds '*' is not Alerta's answer for all customers.
    af.Backend.get_customers_by_match = lambda self, login, matches: ["*"]
    check("the lookup gives a list", admin, 403)
    af.Backend.get_customers_by_match = lookup
    check("after the faults", admin, 200)
    Path(out).write_text(json.dumps({"problems": problems, "cases": len(cases)}))


# -------------------------------------------------------------- counters

def mode_counters(out):
    import threading
    import alerta_fast as af
    from alerta.app import db
    from alerta.models.key import ApiKey
    app, client, problems = af.app, af.app.test_client(), []
    with app.app_context():
        key = ApiKey(user="c-admin", scopes=["admin"], text="page check")
        key.create()
    head = {"X-API-Key": key.key}

    def page():
        r = client.get(PATH, headers=head)
        if r.status_code != 200:
            raise SystemExit(f"page gave {r.status_code}")
        return r.get_json()["counters"]

    def expect(what, got, wanted):
        if got != wanted:
            problems.append(f"{what}: {got}, wanted {wanted}")

    r = client.post("/alert", headers=head, json={"resource": "cnt", "event": "PageCheck", "environment": "Production",
                                                  "severity": "minor", "service": ["check"], "tags": ["a", "b"],
                                                  "attributes": {"x": 1}})
    alert_id = r.get_json()["id"]
    af._local.conn = None
    base = page()
    for _ in range(5):
        client.get("/alerts/count", headers=head)
    now = page()
    delta = {k: now["reuse"][k] - base["reuse"][k] for k in now["reuse"]}
    # /alerts/count five times, one connection taken each.
    expect("reuse kept", delta, {"opened": 0, "kept": 5, "replaced": 0})
    expect("own authentication is counted apart",
           {k: now["reuse_own_auth"][k] - base["reuse_own_auth"][k] for k in now["reuse_own_auth"]},
           {"opened": 0, "kept": 1, "replaced": 0})
    af._local.conn.close()
    client.get("/alerts/count", headers=head)
    later = page()
    expect("a closed connection is replaced", later["reuse"]["replaced"] - now["reuse"]["replaced"], 1)

    def stored_tags():
        with app.app_context():
            return list(db._fetchone("SELECT tags FROM alerts WHERE id=%(id)s", {"id": alert_id}).tags)

    # noecho, on db directly (in one application context per call).
    def one(kind, name, *args):
        before = page()["noecho"]
        with app.app_context():
            try:
                getattr(db, kind)(*args)
            except Exception:
                db.get_db().rollback()
        after = page()["noecho"]
        return {k: after[k] - before[k] for k in after if after[k] != before[k]}

    expect("tags left out", one("update_tags", "", alert_id, stored_tags()), {"tags_left_out": 1})
    expect("tags written", one("update_tags", "", alert_id, ["a", "c"]), {"tags_written": 1})
    with app.app_context():
        attrs = dict(db._fetchone("SELECT attributes FROM alerts WHERE id=%(id)s", {"id": alert_id}).attributes)
    expect("attributes left out", one("update_attributes", "", alert_id, dict(attrs), {}), {"attributes_left_out": 1})
    expect("attributes written", one("update_attributes", "", alert_id, dict(attrs), {"x": 2}),
           {"attributes_written": 1})
    expect("an error counts as neither", one("update_tags", "", alert_id, [object()]), {})
    # Nested: an inner call inside the outer call's read, then the other way round.
    # The inner write is made after the outer call read its row.
    for outer_writes in (True, False):
        have = stored_tags()
        outer = have[:-1] + ["outer"] if outer_writes else have
        inner = have if outer_writes else ["inner"]
        before = page()["noecho"]
        fetchone, once = af.Backend._fetchone, []

        def nested(self, query, vars, *a, _f=fetchone, **k):
            row = _f(self, query, vars, *a, **k)
            if not once and query.startswith("SELECT * FROM alerts WHERE id"):
                once.append(1)
                db.update_tags(alert_id, inner)
            return row
        af.Backend._fetchone = nested
        try:
            with app.app_context():
                db.update_tags(alert_id, outer)
        finally:
            af.Backend._fetchone = fetchone
        after = page()["noecho"]
        expect(f"nested, the outer call {'writes' if outer_writes else 'is left out'}",
               {k: after[k] - before[k] for k in after if after[k] != before[k]},
               {"tags_written": 1, "tags_left_out": 1})
    # 8 threads, 20 calls each, all left out (exact), while the route is read.
    before = page()["noecho"]
    errors = []

    def worker():
        try:
            for _ in range(20):
                with app.app_context():
                    stored = db._fetchone("SELECT tags FROM alerts WHERE id=%(id)s", {"id": alert_id}).tags
                    db.update_tags(alert_id, list(stored))
        except Exception as e:  # noqa: BLE001
            errors.append(type(e).__name__)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for _ in range(5):
        page()  # read while they write
    for t in threads:
        t.join()
    after = page()["noecho"]
    expect("8 threads, errors", errors, [])
    expect("8 threads", after["tags_left_out"] - before["tags_left_out"], 160)
    # savedq: the first search is parsed, the second is kept.
    before = page()["savedq"]
    for _ in range(2):
        client.get("/alerts", headers=head, query_string={"q": "severity:major"})
    after = page()["savedq"]
    expect("savedq", {k: after[k] - before[k] for k in after if after[k] != before[k]}, {"miss": 1, "hit": 1})
    # A refusal in an application context that is held open: the next request
    # there is an ordinary one. The counters are read outside that context.
    for name, headers, wanted in (("blank AuthProxy header", {"X-Proxy-User": "", "X-Proxy-Roles": "admin"}, 403),
                                  ("no credential", {}, 401)):
        before = page()
        with app.app_context():
            expect(f"held context, {name}", client.get(PATH, headers=headers).status_code, wanted)
            expect(f"held context, {name}, next", client.get("/alerts/count", headers=head).status_code, 200)
        after = page()
        for group, n in (("reuse", 1), ("reuse_own_auth", 1)):  # own: the second page() itself
            expect(f"held context, {name}, {group}", sum(after[group].values()) - sum(before[group].values()), n)
    # The mark is gone after every answer, also where the check used the database.
    from flask import g
    get_key = af.Backend.get_key

    def broken(*a, **k):
        raise RuntimeError("page check")

    for name, headers, wanted, fault in (("200", head, 200, False), ("unknown key", {"X-API-Key": "no"}, 401, False),
                                         ("fault", head, 503, True)):
        with app.app_context():
            af.Backend.get_key = broken if fault else get_key
            expect(f"mark, {name}", client.get(PATH, headers=headers).status_code, wanted)
            af.Backend.get_key = get_key
            expect(f"mark, {name}, left in g", "_alerta_fast_page" in g, False)
    # A fork: a new id and zeroed counters in the child.
    parent = client.get(PATH, headers=head).get_json()
    r, w = os.pipe()
    pid = os.fork()
    if not pid:
        try:
            os.close(r)
            af._local.conn = None
            child = af.app.test_client().get(PATH, headers=head).get_json()
            os.write(w, json.dumps([child["worker"], child["counters"]["noecho"]]).encode())
        finally:
            os._exit(0)
    os.close(w)
    with os.fdopen(r, "rb") as f:
        raw = f.read()
    os.waitpid(pid, 0)
    child_id, child_noecho = json.loads(raw)
    expect("the fork has another id", child_id != parent["worker"], True)
    expect("the fork starts at zero", sum(child_noecho.values()), 0)
    Path(out).write_text(json.dumps({"problems": problems}))


# ---------------------------------------------------------------- states

def mode_states(out):
    import alerta_fast as af
    from alerta.models.key import ApiKey
    app, problems = af.app, []
    log, existing = Log("alerta.fast.page"), Log("alerta.fast")
    with app.app_context():
        key = ApiKey(user="s-admin", scopes=["admin"], text="page check")
        key.create()
    head = {"X-API-Key": key.key}
    client = app.test_client()
    r = client.post("/alert", headers=head, json={"resource": "st", "event": "PageCheck", "environment": "Production",
                                                  "severity": "minor", "service": ["check"], "text": CANARY})
    if r.status_code != 201:
        problems.append(f"POST /alert gave {r.status_code}")
    if client.get("/alerts", headers=head, query_string={"q": "text:" + CANARY}).status_code != 200:
        problems.append("the search failed")
    if CANARY not in app.config["DATABASE_URL"] or CANARY not in str(app.config["FWD_DESTINATIONS"]):
        problems.append("a canary is not in the configuration")
    r = client.get(PATH, headers=head)
    body = r.get_json()
    if CANARY in r.get_data(as_text=True) + str(list(r.headers)):
        problems.append("a canary is in the answer")
    if bad_values(body):
        problems.append(f"values outside the list: {bad_values(body)}")
    if body["configuration"] != {"forwarder_listed": True, "forwarder_destinations": "not_empty", "pooler": "unknown"}:
        problems.append(f"configuration {body['configuration']}")
    if shape(body) != wanted_shape(COUNTERS, 0):
        problems.append(f"shape {shape(body)}")
    # A site's own entries in savedq_stats, and a counter that is not a count.
    kept = dict(af.savedq_stats)
    af.savedq_stats.update(site_metric=7, site_object=object(), site_text=CANARY)
    r = client.get(PATH, headers=head)
    if r.status_code != 200 or shape(r.get_json()) != wanted_shape(COUNTERS, 0) or CANARY in r.get_data(as_text=True):
        problems.append(f"savedq_stats with a site's entries: {r.status_code} {r.get_data(as_text=True)[:200]}")
    for value in (CANARY, -1, True, 1.5, None, object()):
        af.savedq_stats["hit"] = value
        r = client.get(PATH, headers=head)
        counts = r.get_json().get("counters", {}).get("savedq", {})
        if r.status_code != 200 or set(counts) != set(COUNTERS["savedq"]) or counts["hit"] != "unknown":
            problems.append(f"savedq_stats hit {value!r}: {r.status_code} {counts}")
    af.savedq_stats.clear()
    af.savedq_stats.update(kept)
    for name, state in body["patches"].items():
        # `page` is on, nosentry is on only when Alerta was not imported before.
        if state["named"] is not True or state["state"] != "on":
            problems.append(f"{name}: {state}")
    if set(body["patches"]) != set(af.ALL):
        problems.append(f"patches listed: {sorted(body['patches'])}")
    if body["hints"]:
        problems.append("an unexpected hint")
    # A patch that somebody replaced after the start.
    real = af.Backend._log
    af.Backend._log = lambda self, cursor, query, vars: None
    state = client.get(PATH, headers=head).get_json()["patches"]["nolog"]
    if state["state"] != "replaced":
        problems.append(f"nolog after a replacement: {state}")
    af.Backend._log = real
    af.savedq_disable("text of the site " + CANARY)
    state = client.get(PATH, headers=head).get_json()["patches"]["savedq"]
    if state != {"named": True, "state": "off", "reason": "other"}:
        problems.append(f"savedq after savedq_disable: {state}")
    r = client.get(PATH, headers=head)
    if CANARY in r.get_data(as_text=True) + str(list(r.headers)) or bad_values(r.get_json()):
        problems.append("site text is in the answer")
    if log.lines:
        problems.append(f"the page's logger has {log.lines}")
    if not any(CANARY in line for line in existing.lines):
        problems.append("the control failed: site text is not on alerta.fast")
    Path(out).write_text(json.dumps({"problems": problems}))


# ---------------------------------------------------------------- parent

def run(mode, addon, env):
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        out = f.name
    base_env = {k: v for k, v in os.environ.items() if not k.startswith(("ALERTA_FAST", "SENTRY", "PAGE_", "SECRET_KEY",
                                                                       "AUTH_REQUIRED"))}
    base_env.update(env)
    r = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()), "--child", mode, str(addon), out],
                       env=base_env, capture_output=True, text=True, timeout=180)
    text = Path(out).read_text() if os.path.exists(out) else ""
    os.unlink(out)
    err = r.stderr.strip().splitlines()[-1][:300] if r.returncode and r.stderr.strip() else None
    return r.returncode, json.loads(text) if text else None, err


def main(out):
    conf = tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False)
    conf.write("HMAC_AUTH_CREDENTIALS = [{'key': 'hawk-id', 'secret': 'hawk-secret-0123', 'algorithm': 'sha256'}]\n"
               "AUTH_PROXY = True\nADMIN_USERS = ['proxyadmin']\n")
    conf.close()
    secure = {"SECRET_KEY": GOOD_KEY, "AUTH_REQUIRED": "true", "ALERTA_SVR_CONF_FILE": conf.name,
              "HAWK_SECRET": "hawk-secret-0123"}
    # The states part: canaries in the configuration. The destination takes no action.
    states_conf = tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False)
    states_conf.write(f"FWD_DESTINATIONS = [('http://127.0.0.1:9/{CANARY}', {{'key': '{CANARY}'}}, ['none'])]\n")
    states_conf.close()
    states = {**secure, "ALERTA_SVR_CONF_FILE": states_conf.name,
              "DATABASE_URL": os.environ["DATABASE_URL"] + f"?application_name={CANARY}"}
    plain = {"SECRET_KEY": GOOD_KEY}
    results = []

    def record(name, result, code, err, problems):
        problems = list(problems) + ([] if code == 0 else [f"exit {code}: {err}"]) + ([] if result else ["no result"])
        results.append({"case": name, "problems": problems, "result": result})

    # off: this add-on and the base blob, both without `page`.
    for flags in ("safe", "safe,hot,noecho,savedq", FULL.removesuffix(",page")):
        env = {**plain, "ALERTA_FAST": flags}
        c1, old, e1 = run("off", BASE, {**env, "PAGE_SEED": "1"})
        c2, new, e2 = run("off", ADDON, env)
        problems = []
        if old and new:
            extra = set(new["functions"]) - set(old["functions"])
            if extra - {"_record"}:
                problems.append(f"new functions with page off: {sorted(extra)}")
            changed = [n for n in old["functions"] if new["functions"].get(n) != old["functions"][n]]
            if changed:
                problems.append(f"functions differ from the base: {changed}")
            if new["bindings"] != old["bindings"]:
                problems.append("a binding differs from the base")
            if new["route"]:
                problems.append("the route exists with page off")
            if new["answers"] != old["answers"]:
                problems.append("an answer differs from the base")
        record(f"off: {flags}", new and {"functions": len(new["functions"])}, c1 or c2, e1 or e2, problems)

    for name, env, why in (("AUTH_REQUIRED off", {"SECRET_KEY": GOOD_KEY, "AUTH_REQUIRED": "false"}, "auth_required_off"),
                           ("SECRET_KEY empty", {"SECRET_KEY": "", "AUTH_REQUIRED": "true"}, "secret_key"),
                           ("SECRET_KEY default", {"SECRET_KEY": "changeme", "AUTH_REQUIRED": "true"}, "secret_key"),
                           ("path taken", {"SECRET_KEY": GOOD_KEY, "AUTH_REQUIRED": "true", "PAGE_TAKEN": "1"},
                            "path_taken")):
        code, result, err = run("refuse", ADDON, {**env, "ALERTA_FAST": "safe,noecho,page", "PAGE_WHY": why})
        record(f"refuse: {name}", result, code, err, (result or {}).get("problems", []))

    for name, mode, flags, env in (("matrix", "matrix", "safe,page", secure),
                                   ("tenant", "tenant", "safe,page", {**secure, "CUSTOMER_VIEWS": "true"}),
                                   ("counters", "counters", COUNT_FLAGS, secure), ("states", "states", FULL, states)):
        code, result, err = run(mode, ADDON, {**env, "ALERTA_FAST": flags})
        record(name, result, code, err, (result or {}).get("problems", []))

    failed = sum(1 for r in results if r["problems"])
    Path(out).write_text(json.dumps({"ok": not failed, "cases": len(results), "failed": failed, "addon": str(ADDON),
                                     "results": results}, indent=1))
    for r in results:
        print(("FAILED " if r["problems"] else "ok     ") + r["case"] + (f": {r['problems']}" if r["problems"] else ""))
    print(f"page check: {len(results) - failed} of {len(results)} parts pass")
    os.unlink(conf.name)
    os.unlink(states_conf.name)
    return 1 if failed else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        child_main(sys.argv[2], sys.argv[3], sys.argv[4])
    else:
        sys.exit(main(sys.argv[1]))
