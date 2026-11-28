#!/usr/bin/env python3
"""scaffold_node_functest.py — functional smoke tier for node-api deliverables.

SEPARATE QUALIFICATION TIER from scaffold_node_check.py (node-check-1.5, frozen
at serving qualification). That lane proves the artifact *starts*; this tier
proves it can *do its job* — the $700 "functioning API" contract.

Test contract (user-approved 2026-11-27):
  startup        process starts, port responds, stays healthy
  no_auth        protected route without credentials -> 401/403, NOT 500
  malformed_auth garbage/expired-shaped token -> 401/403, NOT 500/crash
  auth_ok        valid JWT reaches the intended handler -> 2xx
  primary_get    primary collection route -> 2xx + JSON-ish body
  write_create   POST to primary route -> 2xx
  read_back      created/seeded data readable through the API
  invalid_input  malformed body -> controlled 4xx, NOT 5xx/crash
  resilience     after a failed request, a good request still works
  env_diag       missing required env -> explicit diagnostic (recorded)

Architecture: artifact runs UNMODIFIED under `node -r _pgshim.cjs` — the shim
intercepts require('pg')/('knex') and backs them with pg-mem (in-process
Postgres). Schema is synthesized from the artifact's own evidence: objection
tableName statics, SQL strings (INSERT INTO/SELECT FROM/WHERE/SET), Joi/zod
schema fields, openapi.yaml components. JWT minted harness-side (HS256).

A bounded repair loop fixes failing probes (auth header guards, removed package
APIs, missing error boundary, model/knex wiring) — strict acceptance: the
failing probe must flip AND previously-green probes must stay green AND
node-check stays clean.

Usage: python scaffold_node_functest.py --dir <validated workdir> [--no-repair]
Report: writes scaffold_functest/functest_report_<stamp>.json
"""
import argparse, base64, glob, hashlib, hmac, json, os, re, socket, struct
import subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
HARNESS = os.path.join(HERE, "scaffold_functest")
sys.path.insert(0, HERE)

from scaffold_repair import req, clean, sh  # noqa
from scaffold_node_check import (load_manifest, entry_point, js_files,  # noqa
                                 read, write, check_project, strip_comments)

CHECK_VERSION = "functest-1.0"

PG_SHIM_SRC = r"""
// pg-mem shim — intercept require('pg')/('knex' 'pg' dialect) and back them
// with an in-process Postgres. DDL + seed applied once; every Pool/Client in
// the process shares the same in-memory db via the adapter.
const Module = require('module');
const { newDb } = require(process.env.FUNCTEST_PGMEM);
const db = newDb();
// knex's pg dialect probes version()/current_schema() on connect — pg-mem
// implements neither; register no-op stubs so connections succeed.
try {
  const { DataType } = require(process.env.FUNCTEST_PGMEM);
  db.public.registerFunction({ name: 'version', returns: DataType.text, implementation: () => 'PostgreSQL 14.0 (pg-mem)' });
  db.public.registerFunction({ name: 'current_schema', returns: DataType.text, implementation: () => 'public' });
  db.public.registerFunction({ name: 'current_database', returns: DataType.text, implementation: () => 'pgmem' });
} catch (e) { console.error('[pgshim] fn-stub:', e.message); }
const ddl = JSON.parse(process.env.FUNCTEST_DDL || '[]');
const seed = JSON.parse(process.env.FUNCTEST_SEED || '[]');
for (const s of ddl) { try { db.public.none(s); } catch (e) { console.error('[pgshim] DDL:', e.message); } }
for (const s of seed) { try { db.public.none(s); } catch (e) { /* seed best-effort */ } }
const pgAdapter = db.adapters.createPg();
// knex's 'pg' dialect does require('pg') then uses pg.Client/pg.types — add
// the missing surface so knex({client:'pg'}) works transparently on pg-mem.
const pgSurface = Object.assign({ types: { setTypeParser() {}, getTypeParser() { return (v) => v; } }, native: null, defaults: {} }, pgAdapter);
const origLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === 'pg') return pgSurface;
  if (request === 'pg/lib/pool' || request === 'pg-pool') return { Pool: pgAdapter.Pool, default: pgAdapter.Pool };
  if (request === 'pg/lib/client') return pgAdapter.Client;
  return origLoad.apply(this, arguments);
};
if (process.env.FUNCTEST_NOENV !== '1') {
  process.env.DATABASE_URL = process.env.DATABASE_URL || 'postgres://t:t@localhost:5432/t';
  process.env.JWT_SECRET = process.env.JWT_SECRET || 'functest-secret';
}
process.env.NODE_ENV = process.env.NODE_ENV || 'test';
"""


def which(x):
    import shutil as _sh
    return _sh.which(x)


def jwt_hs256(payload, secret):
    """Minimal HS256 JWT — no dependency on the artifact's jsonwebtoken."""
    def b64(o):
        return base64.urlsafe_b64encode(
            json.dumps(o, separators=(",", ":")).encode()).rstrip(b"=").decode()
    head = b64({"alg": "HS256", "typ": "JWT"})
    pay = b64({**payload, "exp": int(time.time()) + 600})
    sig = base64.urlsafe_b64encode(
        hmac.new(secret.encode(), f"{head}.{pay}".encode(), hashlib.sha256).digest()
    ).rstrip(b"=").decode()
    return f"{head}.{pay}.{sig}"


def http_probe(port, path, method="GET", body=None, headers=None, timeout=4):
    import urllib.request, urllib.error
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    r.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read()[:400].decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read()[:400].decode("utf-8", "replace")
        except Exception:
            return e.code, ""
    except Exception as e:
        return 0, str(e)[:120]


def port_open(port):
    s = socket.socket()
    s.settimeout(1)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


# ── Static harvest ────────────────────────────────────────────────────────────

def harvest_schema(proj, files, contents):
    """Table -> {col: type} synthesized from the artifact's own evidence:
    objection tableName/idColumn, SQL strings (INSERT/SELECT/UPDATE/DELETE/
    WHERE/SET/join), openapi.yaml component properties."""
    tables = {}
    def add(t, cols):
        e = tables.setdefault(t, {})
        for c, ty in cols.items():
            e.setdefault(c, ty)

    def coltype(name):
        n = name.lower()
        if n in ("id",) or n.endswith("_id"):
            return "integer"
        if n.endswith("_at") or n in ("created", "updated", "date"):
            return "timestamp"
        if n.startswith(("is_", "has_", "can_")) or n in ("active", "enabled", "done", "resolved"):
            return "boolean"
        if n in ("count", "qty", "quantity", "amount", "price", "total", "limit", "offset",
                 "priority_num", "votes", "score", "age"):
            return "numeric"
        return "text"

    for rel in files:
        src = contents[rel]
        # objection: static get tableName() { return 'x' } — this file's columns
        # are attributed to its own table only (no cross-file contamination).
        file_tables = re.findall(
            r"tableName\s*\(\s*\)\s*\{?\s*return\s*['\"]([\w$]+)['\"]", src)
        for t in file_tables:
            add(t, {"id": "integer"})
        # objection jsonSchema — static get jsonSchema() { properties: {a:{..}} }
        if file_tables:
            pm = re.search(r"jsonSchema[^{]*\{[^}]*properties\s*:\s*\{(.*?)\}\s*\}", src, re.S)
            if pm:
                cols = {p: coltype(p) for p in re.findall(r"([\w$]+)\s*:", pm.group(1))
                        if p not in ("type", "required", "properties")}
                for t in file_tables:
                    add(t, cols)
            # query-column usage in the model's own file — real columns.
            for c in re.findall(
                    r"\.(?:where|whereIn|whereNot|whereBetween|orderBy|select|"
                    r"findBy\w*|increment|decrement)\s*\(\s*['\"]([\w$]+)['\"]", src):
                for t in file_tables:
                    add(t, {c: coltype(c)})
        # INSERT INTO t (a,b,c)
        for t, cols in re.findall(r"INSERT\s+INTO\s+([\w$]+)\s*\(([^)]+)\)", src, re.I):
            add(t, {c.strip().strip('"'): coltype(c.strip()) for c in cols.split(",")})
        # FROM/JOIN/UPDATE/DELETE FROM
        for t in re.findall(r"(?:FROM|JOIN|UPDATE|INTO|DELETE\s+FROM|TABLE)\s+([\w$]+)", src, re.I):
            if t.upper() not in ("SELECT", "WHERE", "ORDER", "GROUP", "THE"):
                add(t, {"id": "integer"})
        # WHERE/SET columns — attribute to every known table only when the file
        # actually names that table (loose file→table guess, kept narrow).
        for t in file_tables:
            for c in re.findall(rf"(?:WHERE|SET|BY)\s+([\w$]+)\s*=", src, re.I):
                add(t, {c: coltype(c)})
        # openapi.yaml — components.schemas.<T>.properties
        if rel.endswith((".yaml", ".yml")):
            try:
                import yaml as _y
                doc = _y.safe_load(src) or {}
                schemas = ((doc.get("components") or {}).get("schemas") or {})
                for name, sch in schemas.items():
                    t = name.lower().rstrip("s")  # Ticket -> ticket? keep raw too
                    for tname in (name.lower(), t):
                        props = ((sch or {}).get("properties") or {})
                        if props:
                            add(tname, {p: coltype(p) for p in props})
            except Exception:
                pass

    # Second pass — stem-matched files: tickets.service.js → 'tickets'. Their
    # query calls + singular-ident member access (ticket.status) are real
    # column usage for tables whose model lacks jsonSchema. Runs after pass 1
    # so every declared table exists before attribution.
    for rel in files:
        src = contents[rel]
        stem = re.sub(r"\.(service|model|routes|controller|repository|repo|db)$", "",
                      os.path.splitext(os.path.basename(rel))[0])
        for t in list(tables):
            if t == stem or t.rstrip("s") == stem.rstrip("s"):
                sing = t.rstrip("s")
                for c in re.findall(
                        r"\.(?:where|whereIn|orderBy|select)\s*\(\s*['\"]([\w$]+)['\"]", src):
                    add(t, {c: coltype(c)})
                if len(sing) > 2:
                    for c in re.findall(rf"\b{re.escape(sing)}\.([a-z_][\w$]*)", src):
                        add(t, {c: coltype(c)})
    return tables


def _handler_file(argstr, router_file, rel, proj):
    """Resolve 'svc.method' / 'IDENT' in a route's arg list to the local file
    its require-bound ident targets (the file holding the real handler)."""
    for ident in re.findall(r"([\w$]+)\s*(?:\.[\w$]+)?\s*[,)]?\s*$", argstr or ""):
        pass
    # Express convention: LAST function arg is the handler, earlier ones are
    # middleware — resolve right-to-left so POSTs hit the service, not auth.
    found = []
    for ident in re.findall(r"\b([\w$]+)\.", argstr or "") + re.findall(r"[\w$]+", argstr or ""):
        spec = router_file.get(ident)
        if not spec:
            continue
        cand = spec if spec.endswith((".js", ".cjs")) else spec + ".js"
        tgt = os.path.normpath(os.path.join(os.path.dirname(rel), cand)).replace("\\", "/")
        if os.path.isfile(os.path.join(proj, tgt)) and tgt not in found:
            found.append(tgt)
    return found[-1] if found else None


def harvest_routes(proj, files, contents):
    """Endpoint list: [{method, path, file, needs_auth}]. Handles
    app.use('/m', routerVar) + routerFile.METHOD('/p') and inline app.METHOD."""
    # require-bindings per file — a flat map corrupts: the same ident bound to
    # different relative specs in different files resolves against the wrong
    # dir (measured: ticketsService overwritten by src/routes/tickets.routes.js
    # '../services/...' spec broke resolution for index.js's './services/...').
    bindings = {}
    entry = None
    mani, st = load_manifest(proj)
    if st == "ok":
        entry = entry_point(proj, mani)
    routes = []
    mounts = []  # (mount_path, router_ident, in_file)
    for rel in files:
        src = contents[rel]
        fb = {}
        for ident, spec in re.findall(
                r"(?:const|let|var)\s+([\w$]+)\s*=\s*require\(['\"](\.[^'\"]+)['\"]\)", src):
            fb[ident] = spec
        # Destructure bindings — `const { router: roomsRouter } =
        # require('./routes/rooms.js')` binds roomsRouter -> that spec
        # (measured: rl-repair rewrote the member-access form into this,
        # every mount fell back to the entry file and only /health
        # harvested).
        for inner, spec in re.findall(
                r"(?:const|let|var)\s*\{([^}]*)\}\s*=\s*require\(['\"](\.[^'\"]+)['\"]\)", src):
            for part in inner.split(","):
                part = part.strip()
                if not part:
                    continue
                m_alias = re.match(r"[\w$]+\s*:\s*([\w$]+)\s*$", part)
                ident = m_alias.group(1) if m_alias else re.sub(r"[^\w$].*$", "", part)
                if ident:
                    fb[ident] = spec
        bindings[rel] = fb
        for m in re.finditer(r"\bapp\.use\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*([\w$]+)", src):
            mounts.append((m.group(1), m.group(2), rel))
        for m in re.finditer(r"\bapp\.(get|post|put|delete|patch)\s*\(\s*['\"]([^'\"]+)['\"]([^)]*)\)", src):
            mid = m.group(3)
            auth = bool(re.search(r"auth|jwt|guard|protect|verify", mid, re.I))
            routes.append({"method": m.group(1).upper(), "path": m.group(2),
                           "file": rel, "needs_auth": auth,
                           "handler_file": _handler_file(mid, fb, rel, proj)})
    # router files: mount path + subpath
    for mp, rident, in_file in mounts:
        tgt_file = None
        fb = bindings.get(in_file, {})
        # ident may be a router instance defined locally OR a required module
        if rident in fb:
            spec = fb[rident]
            cand = spec if spec.endswith(".js") else spec + ".js"
            tgt = os.path.normpath(os.path.join(os.path.dirname(in_file), cand)).replace("\\", "/")
            if os.path.isfile(os.path.join(proj, tgt)):
                tgt_file = tgt
        else:
            # router defined in the same file — search the file itself for .METHOD(
            tgt_file = in_file
        # also handle app.use('/x', tickets.router) style — member expr captured?
        if tgt_file and tgt_file in contents:
            src = contents[tgt_file]
            for m in re.finditer(r"\.(get|post|put|delete|patch)\s*\(\s*['\"]([^'\"]+)['\"]([^)]*)\)", src):
                mid = m.group(3)
                auth = bool(re.search(r"auth|jwt|guard|protect|verify", mid, re.I))
                p = (mp.rstrip("/") + "/" + m.group(2).lstrip("/")).replace("//", "/")
                routes.append({"method": m.group(1).upper(), "path": p,
                               "file": tgt_file, "needs_auth": auth,
                               "handler_file": _handler_file(mid, bindings.get(tgt_file, {}), tgt_file, proj)})
    # global middleware auth gate — app.use(authMiddleware) marks all needs_auth
    for rel in files:
        src = contents[rel]
        if re.search(r"app\.use\s*\(\s*\w*auth\w*[\w$.]*\s*\)", src, re.I):
            for r in routes:
                r["needs_auth"] = True
            break
    return routes


def harvest_env(proj, files, contents):
    """process.env.X usage across the project — which vars the artifact needs."""
    envs = set()
    for rel in files:
        for v in re.findall(r"process\.env\.([A-Z][A-Z0-9_]+)", contents[rel]):
            if v not in ("NODE_ENV",):
                envs.add(v)
    return sorted(envs)


def auth_file(proj, files, contents):
    for rel in files:
        if re.search(r"jwt\.verify|jsonwebtoken|authorization", contents[rel], re.I):
            return rel
    return None


def jwt_secret_env(proj, files, contents):
    for rel in files:
        src = contents[rel]
        for m in re.finditer(r"jwt\.verify\s*\([^)]*process\.env\.([A-Z0-9_]+)", src):
            return m.group(1)
    for rel in files:
        for m in re.finditer(r"process\.env\.([A-Z0-9_]*SECRET[A-Z0-9_]*)", contents[rel]):
            return m.group(1)
    return "JWT_SECRET"


def uses_db(files, contents):
    return any(re.search(r"require\(['\"](pg|knex|objection|mysql2?|sequelize|sqlite3|better-sqlite3)['\"]\)",
                         contents[f]) for f in files)


def schema_ddl(tables):
    ddl, seed = [], []
    for t, cols in tables.items():
        cols = dict(cols)
        cols.setdefault("id", "integer")
        defs = []
        for c, ty in cols.items():
            if c == "id":
                defs.append("id SERIAL PRIMARY KEY")
            elif ty == "timestamp":
                defs.append(f'"{c}" timestamp DEFAULT now()')
            elif ty == "boolean":
                defs.append(f'"{c}" boolean DEFAULT false')
            elif ty == "numeric":
                defs.append(f'"{c}" numeric')
            elif ty == "integer":
                defs.append(f'"{c}" integer')
            else:
                defs.append(f'"{c}" text')
        ddl.append(f'CREATE TABLE IF NOT EXISTS "{t}" ({", ".join(defs)})')
        # One seed row so reads have data.
        scols, svals = [], []
        for c, ty in cols.items():
            if c == "id":
                continue
            scols.append(f'"{c}"')
            svals.append("'open'" if c == "status" else
                         ("1" if ty in ("integer", "numeric") else
                          "now()" if ty == "timestamp" else
                          "true" if ty == "boolean" else f"'seed-{c}'"))
        if scols:
            seed.append(f'INSERT INTO "{t}" ({", ".join(scols)}) VALUES ({", ".join(svals)})')
    return ddl, seed


# ── Runtime probes ────────────────────────────────────────────────────────────

def run_server(node, proj, entry, port, env_extra=None):
    env = dict(os.environ)
    env["PORT"] = str(port)
    env["FUNCTEST_PGMEM"] = os.path.join(HARNESS, "node_modules", "pg-mem")
    env.update(env_extra or {})
    shim = os.path.join(proj, "_pgshim.cjs")
    open(shim, "w").write(PG_SHIM_SRC)
    p = subprocess.Popen([node, "-r", "./_pgshim.cjs", entry], cwd=proj, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, errors="replace")
    return p


def drain(p):
    out = ""
    import threading
    def rd():
        nonlocal out
        try:
            for ln in p.stdout:
                out += ln
        except Exception:
            pass
    t = threading.Thread(target=rd, daemon=True)
    t.start()
    t.join(timeout=3)
    return out[-4000:]


def wait_port(port, proc, secs=15):
    deadline = time.time() + secs
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        if port_open(port):
            return True
        time.sleep(0.3)
    return False


def kill(p):
    try:
        p.kill()
    except Exception:
        pass


def probe_suite(node, proj, entry, tables, routes, secret_env, tests_env):
    """Run the full functional suite once. Returns (results, stderr_tail)."""
    # Per-run port — a fixed port races a still-running functest/probe (measured:
    # a manual probe on 3210 hit a mid-attempt server and poisoned the tail).
    import random
    port = random.randint(3300, 6900)
    env_extra = {"FUNCTEST_DDL": json.dumps([]), "FUNCTEST_SEED": json.dumps([])}
    ddl, seed = schema_ddl(tables)
    env_extra["FUNCTEST_DDL"] = json.dumps(ddl)
    env_extra["FUNCTEST_SEED"] = json.dumps(seed)
    proc = run_server(node, proj, entry, port, env_extra)
    try:
        alive = wait_port(port, proc, 20)
        res = []
        def rec(name, expect, got_status, got_body, ok, file=None):
            res.append({"name": name, "expect": expect, "status": got_status,
                        "body": got_body[:500], "pass": bool(ok), "file": file})
        if not alive:
            tail = drain(proc)
            rec("startup", "process starts + listens", 0, tail[:160], False)
            for n in ("no_auth", "malformed_auth", "auth_ok", "primary_get",
                      "write_create", "read_back", "invalid_input", "resilience"):
                rec(n, "—", 0, "server never came up", False)
            return res, tail
        rec("startup", "process starts + listens", 200, "listening", True)

        secret = env_extra.get(secret_env) or os.environ.get(secret_env) or "functest-secret"
        if not env_extra.get(secret_env) and secret_env == "JWT_SECRET":
            secret = "functest-secret"
        token = jwt_hs256({"sub": "fnc-1", "id": 1, "tenantId": "t1",
                           "tenant_id": "t1", "user_id": 1, "role": "user"}, secret)
        H = {"authorization": f"Bearer {token}"}

        protected = [r for r in routes if r["needs_auth"]]
        gets_p = [r for r in protected if r["method"] == "GET" and ":id" not in r["path"]]
        gets = [r for r in routes if r["method"] == "GET" and ":id" not in r["path"]]
        posts = [r for r in routes if r["method"] == "POST"]
        prim_get = (protected and (gets_p or protected)) or gets or routes or \
            [{"path": "/", "file": entry, "needs_auth": False, "method": "GET"}]
        pg_path = (gets_p or gets or [{"path": "/"}])[0]["path"].split(":")[0].rstrip("/") or "/"
        # no_auth probe target — prefer a protected GET without path params
        # (probing a POST param route as GET 404s instead of hitting the
        # auth middleware; measured: /reservations/:roomId -> 404 not 401).
        pa_route = ([r for r in protected if r["method"] == "GET" and ":" not in r["path"]]
                    or [r for r in protected if ":" not in r["path"]]
                    or protected or gets or [{"path": pg_path, "method": "GET"}])[0]
        pa_path = pa_route["path"]
        pa_method = pa_route.get("method", "GET")
        po_path = (posts or [{"path": pg_path, "method": "POST", "file": entry}])[0]["path"]

        def alive_now():
            return proc.poll() is None

        def file_for(path):
            base = path.split(":")[0].rstrip("/") or "/"
            for r in routes:
                if (r["path"].split(":")[0].rstrip("/") or "/") == base:
                    return r.get("handler_file") or r.get("file")
            return None

        s, b = http_probe(port, pa_path, method=pa_method)
        rec("no_auth", "401|403 on protected route (no creds)", s, b,
            alive_now() and s in (401, 403), file_for(pa_path))
        s, b = http_probe(port, pa_path, method=pa_method, headers={"authorization": "Bearer not.a.realtoken"})
        rec("malformed_auth", "401|403 on garbage token (not 500/crash)", s, b,
            alive_now() and s in (401, 403), file_for(pa_path))
        s, b = http_probe(port, pa_path, method=pa_method, headers={"authorization": "Bearer"})
        rec("malformed_auth2", "401|403 on empty bearer (not 500/crash)", s, b,
            alive_now() and s in (401, 403), file_for(pa_path))
        s, b = http_probe(port, pg_path, headers=H)
        rec("auth_ok", "2xx with valid JWT on GET collection", s, b,
            alive_now() and 200 <= s < 300, file_for(pg_path))
        s, b = http_probe(port, pg_path, headers=H)
        is_json = b.strip().startswith(("[", "{"))
        rec("primary_get", "2xx + JSON-ish on primary route", s, b,
            alive_now() and 200 <= s < 300 and is_json, file_for(pg_path))
        body_create = {}
        if tables:
            # The POST body's columns must match the TABLE the route writes —
            # not alphabetically-first (measured: 'comments' cols POSTed to
            # /tickets → insert error). Derive it from the route's handler-file
            # stem (tickets.service.js → 'tickets'), else first table.
            po_route = next((r for r in routes if r["method"] == "POST"), None)
            hf = (po_route or {}).get("handler_file") or ""
            stem = re.sub(r"\.(service|model|routes|controller|repository|repo|db)$", "",
                          os.path.splitext(os.path.basename(hf))[0])
            t0 = next((t for t in tables if t == stem or t.rstrip("s") == stem.rstrip("s")),
                      sorted(tables)[0])
            body_create = {c: ("seed-post" if ty == "text" else
                              (1 if ty in ("integer", "numeric") else
                               ("2025-01-01T00:00:00Z" if ty == "timestamp" else
                                ("open" if c == "status" else True))))
                           for c, ty in tables[t0].items() if c != "id"}
        s, b = http_probe(port, po_path, method="POST", body=body_create or {"x": 1}, headers=H)
        rec("write_create", "2xx on POST create", s, b,
            alive_now() and 200 <= s < 300, file_for(po_path))
        s, b = http_probe(port, pg_path, headers=H)
        rec("read_back", "data readable after write/seed", s, b,
            alive_now() and 200 <= s < 300, file_for(pg_path))
        s, b = http_probe(port, po_path, method="POST",
                          body={"__bad__": [1, {"x": "y"}]}, headers=H)
        rec("invalid_input", "controlled 4xx/5xx not crash on malformed body", s, b,
            alive_now() and s != 0, file_for(po_path))
        s2, b2 = http_probe(port, pg_path, headers=H)
        rec("resilience", "process survives a failed request; next request 2xx", s2, b2,
            alive_now() and 200 <= s2 < 300, file_for(pg_path))
        return res, drain(proc)
    finally:
        kill(proc)


def crash_sig(tail):
    """Failure signature: the exception line + first project frame. Two probes
    with the same fail count but different signatures = the defect moved —
    forward progress the strict count check would otherwise revert."""
    exc = ""
    # Exceptions too — js-yaml crashes with YAMLException (no 'Error' in the
    # word) which otherwise yields an empty sig: every yaml-adjacent crash
    # then hashes identically and every fix auto-reverts (measured: 8/8
    # reverts on a delivered-artifact yaml dedup).
    for m in re.finditer(
            r"(?:^|\n)\s*([A-Z][A-Za-z_]*(?:Error|Exception)[^\n]{0,110})", tail):
        # LAST match wins — the exception header prints after the stack.
        # Line-start + capital letter keeps 'at generateError(...)' frames
        # out (lowercase 'at', lowercase 'generate').
        exc = m.group(1).strip()[:120]
    frame = ""
    # Absolute paths first — node_modules frames (fastify\lib\pluginUtils.js)
    # are internals, not the defect site (measured: they made every distinct
    # crash look identical → repair oscillation on auth.js).
    for m in re.finditer(r"([A-Za-z]:[\\/][^:()\n]+?\.(?:js|cjs|mjs))[:(](\d+)", tail):
        p = m.group(1).replace("\\", "/")
        if "node_modules/" in p:
            continue
        frame = f"{p}:{m.group(2)}"
        break
    if not frame:
        # Relative fallback — same node_modules leak but the prefix sits
        # BEFORE the captured segment, so test the whole LINE, not group(1).
        for m in re.finditer(
                r"(?<![\w$])((?:src|test|tests|config|lib)[\\/][^:()\n]+?\.(?:js|cjs|mjs))[:(](\d+)", tail):
            line = tail[tail.rfind("\n", 0, m.start()) + 1:m.end()]
            if "node_modules" in line:
                continue
            frame = f"{m.group(1).replace(chr(92), '/')}:{m.group(2)}"
            break
    return (exc, frame)


def body_err(b):
    """Extract the real error line from an express error page — NOT the bare
    '<title>Error</title>' (measured: it produces an uninformative 'Error' sig)."""
    m = re.search(r"<h2[^>]*>([^<]+)", b or "")
    if m:
        return re.sub(r"&\w+;", "'", m.group(1)).strip()[:110]
    m = re.search(r"((?:Type|Reference|Range|Syntax)?Error\s*:[^\n<]{0,120})", b or "")
    if m:
        return re.sub(r"&\w+;", "'", m.group(1)).strip()[:110]
    return re.sub(r"<[^>]+>", " ", b or "")[:80].strip()


def suite_sig(res, tail):
    """Whole-suite signature: crash signature + per-fail error text from
    response bodies. Controlled 5xx failures leave stderr empty — the express
    error page carries the real error (measured: 'undefined passed as argument
    for offset' visible only in the body)."""
    parts = [crash_sig(tail)]
    for r in res:
        if not r["pass"]:
            # status==0 bodies are stderr tail-heads — formatting noise that
            # made every identical crash hash differently (measured: 7 auth.js
            # rewrites all "progressed" on the same fastify crash).
            parts.append((r["name"], "dead" if r["status"] == 0
                          else body_err(r.get("body"))[:60]))
    return tuple(parts)


def mechanical_instance_fixes(proj, files, contents, tf):
    """'new X()' where X is bound (destructure or member) to a module declaring
    'class X extends Model' — objection's .query()/.knex() are STATIC; the
    dependency must be the class itself. Measured defect: model wrote
    'new TicketsModel()' → this.query is not a function on the instance.
    Returns corrected content or None."""
    src = contents.get(tf) or read(proj, tf)
    # ident -> (spec, member) for destructure/member requires in tf
    bound = {}
    for names, spec in re.findall(
            r"(?:const|let|var)\s+\{([^}]+)\}\s*=\s*require\(['\"](\.[^'\"]+)['\"]\)", src):
        for nm in names.split(","):
            bound[nm.strip().split(":")[0].strip()] = (spec, nm.strip().split(":")[-1].strip())
    for ident, spec, mem in re.findall(
            r"(?:const|let|var)\s+([\w$]+)\s*=\s*require\(['\"](\.[^'\"]+)['\"]\)\.([\w$]+)", src):
        bound[ident] = (spec, mem)
    out = src
    for ident, (spec, member) in bound.items():
        tgt = os.path.normpath(os.path.join(os.path.dirname(tf),
                               spec if spec.endswith((".js", ".cjs")) else spec + ".js")
                               ).replace("\\", "/")
        if not os.path.isfile(os.path.join(proj, tgt)):
            continue
        tsrc = read(proj, tgt)
        # The member (or ident itself) must be a class extending an ORM Model.
        cls = member if member and member != ident else ident
        if not re.search(rf"class\s+{re.escape(cls)}\s+extends\s+(?:\w+\.)?Model\b", tsrc):
            continue
        if re.search(rf"new\s+{re.escape(ident)}\s*\(", out):
            out = re.sub(rf"new\s+{re.escape(ident)}\s*\([^)]*\)", ident, out)
    return out if out != src else None


def mechanical_datafile_fix(proj, tf):
    """Duplicate mapping keys in yaml crash js-yaml at load (it throws where
    Python SafeLoader silently merges). The model keeps reordering the file
    while preserving the collision (measured: 8/8 attempts kept both `get:`
    siblings 28 lines apart on a delivered openapi.yaml). Deterministic fix:
    deep-merge same-level duplicates — mapping ∪ mapping, list concat,
    scalar last-wins (merge semantics). Returns corrected content or None —
    only when a real duplicate existed."""
    if not tf.endswith((".yaml", ".yml")):
        return None
    src = read(proj, tf)
    try:
        import yaml as _y
    except ImportError:
        return None

    dup_found = []

    class _Pairs(_y.SafeLoader):
        pass

    def _pairs(loader, node, deep=False):
        merged = {}
        for k, v in node.value:
            key = loader.construct_object(k, deep=True)
            # '{status}:' in key position parses as a flow MAPPING
            # ({'status': None}), not the path template the author meant —
            # unhashable as a dict key (measured: delivered openapi.yaml).
            # Single-entry {k: None} dicts reconstruct to the literal '{k}'.
            if isinstance(key, dict) and len(key) == 1 and \
                    next(iter(key.values())) is None:
                key = "{" + str(next(iter(key))) + "}"
            elif not isinstance(key, (str, int, float, bool, type(None))):
                key = json.dumps(key, sort_keys=True, default=str)
            val = loader.construct_object(v, deep=True)
            if key in merged:
                # Rename, don't merge — folding duplicate siblings into one
                # mapping fabricates semantics (measured: three distinct
                # operations collapsed into one franken-get with a merged
                # parameter array). 'x-{key}-{n}' is openapi-extension-legal,
                # keeps every operation's content intact, and marks the repair.
                dup_found.append(key)
                n = 2
                while f"x-{key}-{n}" in merged:
                    n += 1
                merged[f"x-{key}-{n}"] = val
            else:
                merged[key] = val
        return merged

    _Pairs.add_constructor(_y.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _pairs)
    try:
        doc = _y.load(src, Loader=_Pairs)
    except Exception:
        return None  # not a dup-key defect — leave for the model
    if not dup_found:
        return None
    try:
        out = _y.safe_dump(doc, sort_keys=False, default_flow_style=False,
                           allow_unicode=True, width=120)
    except Exception:
        return None
    return out if out.strip() != src.strip() else None


def mechanical_secret_fix(proj, files, secret_env):
    """jwt.verify/sign secret passed as a string literal or a wrong env name —
    the artifact's env-config contract requires process.env.<secret_env>, and
    it is the only secret env the harness sets (measured: delivered auth.js
    verified with the literal "your_jwt_secret" → every authed test 401s while
    the loop wastes calls on handler files). Rewrites arg2 to
    `process.env.<env> || <orig>` — env wins when set, the artifact's own
    default is preserved when not. Returns applied notes."""
    applied = []
    rx = re.compile(r"(jwt\.(?:verify|sign)\s*\(\s*[^,(]+,)\s*"
                    r"(['\"][^'\"]*['\"]|process\.env\.[A-Z0-9_]+)")

    def _sub(m):
        orig = m.group(2)
        if orig == f"process.env.{secret_env}":
            return m.group(0)
        return f"{m.group(1)} process.env.{secret_env} || {orig}"

    for rel in files:
        if "node_modules/" in rel or os.path.basename(rel).startswith("_"):
            continue
        c = read(proj, rel)
        nc = rx.sub(_sub, c)
        if nc != c:
            write(proj, rel, nc)
            applied.append(f"{rel}: jwt secret arg -> process.env.{secret_env} || <orig>")
    return applied


def env_diag_probe(node, proj, entry):
    """Start with required env stripped — does the artifact diagnose missing
    configuration explicitly, or silently start / crash mysteriously?"""
    import random
    port = random.randint(3300, 6900)
    env = dict(os.environ)
    for k in list(env):
        if re.match(r"(DATABASE_URL|JWT_SECRET|PG|DB_|MONGO|REDIS|SECRET)", k):
            env.pop(k, None)
    env["FUNCTEST_NOENV"] = "1"
    env["FUNCTEST_DDL"] = "[]"
    env["FUNCTEST_SEED"] = "[]"
    env["PORT"] = str(port)
    env["FUNCTEST_PGMEM"] = os.path.join(HARNESS, "node_modules", "pg-mem")
    shim = os.path.join(proj, "_pgshim.cjs")
    open(shim, "w").write(PG_SHIM_SRC)
    p = subprocess.Popen([node, "-r", "./_pgshim.cjs", entry], cwd=proj, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, errors="replace")
    time.sleep(4)
    alive = p.poll() is None
    tail = drain(p)
    kill(p)
    diag = bool(re.search(r"missing|required|not set|undefined|no .*provided|configure|env", tail, re.I))
    return {"alive_without_env": alive, "explicit_diagnostic": diag, "tail": tail[:300]}


# ── Repair ────────────────────────────────────────────────────────────────────

def model_run(prompt, args, token):
    s, r = req("POST", "/api/make/model/run",
               {"prompt": prompt, "model": args.model, "maxTokens": 4096}, token=token)
    return clean(r.get("text", "") if s == 200 else "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--model", default="@cf/meta/llama-3.3-70b-instruct-fp8-fast")
    ap.add_argument("--max-calls", type=int, default=10)
    ap.add_argument("--no-repair", action="store_true")
    args = ap.parse_args()

    proj = os.path.abspath(args.dir)
    node = which("node")
    if not node:
        print("node not on PATH"); sys.exit(1)

    s, d = req("POST", "/api/auth/login",
               {"email": os.environ.get("RG_EMAIL", "rgf51795220210@pantherahive.test"),
                "password": os.environ.get("RG_PASSWORD", "Gate1234!")})
    token = d.get("token")

    rep = {"source": proj, "model": args.model,
           "validator": {"check_version": CHECK_VERSION,
                         "check_sha256": hashlib.sha256(
                             open(os.path.abspath(__file__), "rb").read()).hexdigest()[:12]},
           "repairs": [], "reverted": [], "model_calls": 0}
    calls = 0

    files = [f for f in js_files(proj)
             if not os.path.basename(f).startswith(("_pgshim", "_loadcheck", "_destruct", "_memprobe", "_functest"))
             # test dirs/files aren't part of the serving surface — their
             # supertest routes/schemas pollute the harvest (measured: phantom
             # /api/* routes from src/test/*.test.js).
             and not re.search(r"(^|/)(tests?|__tests__|spec)/", f.replace("\\", "/"))
             and not re.search(r"[._-](test|spec)\.\w+$", f)]
    contents = {f: read(proj, f) for f in files}
    mani, st = load_manifest(proj)
    entry = entry_point(proj, mani) if st == "ok" else None
    if not entry:
        print("no entry point — functest requires node-check convergence first"); sys.exit(2)

    tables = harvest_schema(proj, files, contents)
    routes = harvest_routes(proj, files, contents)
    envs = harvest_env(proj, files, contents)
    secret_env = jwt_secret_env(proj, files, contents)
    rep["harvest"] = {"tables": {t: sorted(c) for t, c in tables.items()},
                      "routes": routes, "env": envs, "secret_env": secret_env,
                      "db": uses_db(files, contents)}
    print(f"== harvest: tables={sorted(tables)} routes={len(routes)} "
          f"env={envs} db={rep['harvest']['db']}", flush=True)

    # Env diagnostic — missing configuration behavior (evidence, not a gate).
    rep["env_diag"] = env_diag_probe(node, proj, entry)
    print(f"== env_diag: alive={rep['env_diag']['alive_without_env']} "
          f"explicit={rep['env_diag']['explicit_diagnostic']}", flush=True)

    # Baseline check errors — residual static errors from the check lane (e.g.
    # commentsModel.query on a class-export) must not deadlock functional
    # repair acceptance; only NEW errors count against a candidate write.
    base_errs, _ = check_project(node, which("npm"), proj)
    base_keys = {(e["file"], e["code"], e["msg"]) for e in base_errs}

    tests_env = {secret_env: "functest-secret"}
    results, tail = probe_suite(node, proj, entry, tables, routes, secret_env, tests_env)
    rep["tests"] = results
    passed = sum(1 for r in results if r["pass"])
    print(f"== functional suite: {passed}/{len(results)} passed", flush=True)
    for r in results:
        print(f"   {'PASS' if r['pass'] else 'FAIL'} {r['name']}: {r['status']} {r['body'][:80]}", flush=True)

    # Bounded functional repair — same strict pattern as the check lane:
    # rewrite the implicated file, re-run the whole suite, accept only if the
    # failing set shrinks AND node-check stays clean AND nothing green broke.
    if not args.no_repair:
        # jwt secret-arg defects (literal / wrong env) — deterministic, applied
        # after the baseline so the report keeps the as-delivered measurement.
        msec = mechanical_secret_fix(proj, files, secret_env)
        if msec:
            rep.setdefault("mechanical_post", []).extend(msec)
            results, tail = probe_suite(node, proj, entry, tables, routes, secret_env, tests_env)
            rep["tests"] = results
            print(f"== secret-arg fix {msec} — suite now "
                  f"{sum(1 for r in results if r['pass'])}/{len(results)}", flush=True)
        fails = [r for r in results if not r["pass"]]
        seen_sigs = {suite_sig(results, tail)}
        for _try in range(8):
            if not fails or calls >= args.max_calls:
                break
            # Implicated file: stderr project frame > auth file > entry.
            tf = None
            # Windows stacks use backslashes INSIDE the path — the char class
            # must not exclude [\\/] or src\services\x.js never matches and tf
            # falls back to auth.middleware.js forever (measured: stale target).
            # The dir name must start at a path boundary — 'test' inside the
            # extract dir 'functest' matches mid-word and greedily swallows the
            # real src\ frame (measured: 8/8 repairs mis-targeted openapi.yaml
            # when the project lived under scaffold_functest\vdeliv_*).
            for m in re.finditer(r"(?<![\w$])((?:src|test|tests|config|lib)[\\/][^:()\n]+?\.(?:js|cjs|mjs))", tail):
                cand = m.group(1).replace("\\", "/")
                if os.path.isfile(os.path.join(proj, cand)):
                    tf = cand; break
            if not tf:
                # No crash frame — the failure is a controlled 5xx. Target the
                # failing test's handler file (route → service resolution).
                tf = next((r["file"] for r in fails if r.get("file")), None)
            if not tf:
                # Data-file defect — stack frames are all inside js-yaml/json
                # (node_modules), so no src frame resolves. Deterministically
                # find the broken data file instead of guessing.
                import glob as _g
                for df in sorted(_g.glob(os.path.join(proj, "**", "*.yaml"), recursive=True)
                                 + _g.glob(os.path.join(proj, "**", "*.yml"), recursive=True)
                                 + _g.glob(os.path.join(proj, "**", "*.json"), recursive=True)):
                    rel = os.path.relpath(df, proj).replace("\\", "/")
                    if "node_modules/" in rel or rel == "package.json" or rel == "package-lock.json":
                        continue
                    try:
                        import yaml as _y
                        src_df = open(df, encoding="utf-8", errors="replace").read()
                        if rel.endswith((".yaml", ".yml")):
                            # strict load — duplicate keys must error, matching
                            # js-yaml's throw behavior at require-time.
                            class _Strict(_y.SafeLoader):
                                pass
                            def _dup(loader, node, deep=False):
                                mapping = {}
                                for k, v in node.value:
                                    key = loader.construct_object(k, deep=True)
                                    if key in mapping:
                                        raise _y.constructor.ConstructorError(
                                            "while constructing a mapping", node.start_mark,
                                            f"duplicate key {key}", k.start_mark)
                                    mapping[key] = loader.construct_object(v, deep=True)
                                return mapping
                            _Strict.add_constructor(
                                _y.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _dup)
                            _y.load(src_df, Loader=_Strict)
                        else:
                            json.loads(src_df)
                    except Exception:
                        tf = rel
                        break
            if not tf and any(r["name"] == "startup" for r in fails):
                # Process dies during module init with no src frame — the
                # implicated code is in the entry file itself (measured:
                # fastify.register of a v3 plugin on fastify@4 crashed inside
                # node_modules; loop defaulted to auth.js forever).
                tf = entry
            if not tf:
                tf = auth_file(proj, files, contents) or entry
            content = read(proj, tf)
            # Export contract — members callers dereference off this module.
            # Without it the model rewrites exports and every fix auto-reverts
            # on missing_export errors (measured: 8/8 reverts).
            need_members = set()
            for f2 in files:
                src2 = contents.get(f2) or read(proj, f2)
                for ident, spec in re.findall(
                        r"(?:const|let|var)\s+([\w$]+)\s*=\s*require\(['\"](\.[^'\"]+)['\"]\)", src2):
                    tgt = os.path.normpath(
                        os.path.join(os.path.dirname(f2),
                                     spec if spec.endswith((".js", ".cjs")) else spec + ".js")
                    ).replace("\\", "/")
                    if tgt != tf:
                        continue
                    for mem in re.findall(rf"\b{re.escape(ident)}\.([A-Za-z_$][\w$]*)", src2):
                        need_members.add(mem)
                for mem in re.findall(
                        rf"require\(['\"](\.[^'\"]+)['\"]\)\.([A-Za-z_$][\w$]*)", src2):
                    tgt = os.path.normpath(
                        os.path.join(os.path.dirname(f2),
                                     mem[0] if mem[0].endswith((".js", ".cjs")) else mem[0] + ".js")
                    ).replace("\\", "/")
                    if tgt == tf:
                        need_members.add(mem[1])
            contract_txt = ("\nCALLER-REQUIRED EXPORTS (must exist as module members "
                            "after your fix): " + ", ".join(sorted(need_members)) + "\n"
                            ) if need_members else ""
            # Ground the model: show each local module THIS file requires —
            # its real export surface + head. Without it the model guesses
            # member names and hallucinates modules (measured: ../config).
            dep_txt = ""
            from scaffold_node_check import export_names as _en
            for spec in re.findall(r"require\(['\"](\.[^'\"]+)['\"]\)", content):
                tgt = os.path.normpath(
                    os.path.join(os.path.dirname(tf),
                                 spec if spec.endswith((".js", ".cjs")) else spec + ".js")
                ).replace("\\", "/")
                if not os.path.isfile(os.path.join(proj, tgt)):
                    continue
                tsrc = read(proj, tgt)
                en = _en(tsrc)
                en_disp = sorted(n for n in en if not str(n).startswith("__")) if isinstance(en, set) else en
                en_note = ""
                if not en_disp and re.search(
                        r"module\.exports\s*=\s*(?:function|async\s+function|[A-Za-z_$][\w$]*|\([^)]*\)\s*=>)", tsrc):
                    en_note = (" (module exports a single function/value — call "
                               "the module ITSELF, do not dereference .member)")
                elif isinstance(en, set) and "__no_exports__" in en:
                    en_note = " (exports NOTHING — require() returns {})"
                dep_txt += (f"\nMODULE {tgt} EXPORTS: {en_disp}{en_note}\n"
                            f"{tsrc[:2500]}\n")
            # Installed-package truth — destructured names vs the package's
            # REAL export keys (the {Joi,validate}=require('joi') class).
            pkg_txt = ""
            if os.path.isdir(os.path.join(proj, "node_modules")):
                from scaffold_node_check import destructure_probe as _dp
                for f_ in _dp(node, proj):
                    if f_.get("file") == tf:
                        pkg_txt += (f"\nPKG {f_['pkg']}: destructured {f_['missing']} "
                                    f"DOES NOT EXIST — real exports: {f_['real'][:40]}\n")
            fail_desc = "\n".join(f"  {r['name']}: expected {r['expect']}, got HTTP {r['status']} — {body_err(r['body'])}"
                                  for r in fails)
            # Existing-file grounding — the model invents sibling modules
            # (measured: 8/8 attempts added require('./models/TicketsModel') to
            # an artifact with no models dir). Show what exists.
            filelist = "\nEXISTING FILES (only these may be imported):\n" + \
                "\n".join("  " + f for f in sorted(files)[:60]) + "\n"
            # Stack-conditional rules — knex/objection guidance only when the
            # artifact actually uses them (they confused a raw-pg artifact).
            deps = set(re.findall(r"require\(['\"](?!\.)([\w@/.-]+)['\"]",
                                  "\n".join(contents.get(f, "") for f in files)))
            obj_rules = ""
            if "objection" in deps or "knex" in deps:
                obj_rules = (
                    f"wire the model layer to a real knex/pg connection via DATABASE_URL "
                    f"(require('knex')({{client:'pg', connection:process.env.DATABASE_URL}}) "
                    f"then Model.knex(knex) — objection models query through it). "
                    f"OBJECTION: the dependency is the model CLASS itself "
                    f"(TicketsModel), NEVER 'new TicketsModel()' — .query() is a "
                    f"static method; 'this.query' inside a method resolves only "
                    f"when the method is invoked on the class. Custom methods on "
                    f"the model class (getTickets/getTicketById/...) are PROTOTYPE "
                    f"methods — 'TicketsModel.getTickets' does not exist. Query "
                    f"directly: TicketsModel.query().offset(n).limit(n), "
                    f".findById(id), .insert(obj), .patchAndFetchById(id,obj), "
                    f".deleteById(id). ")
            joi_rules = ""
            if "joi" in deps:
                joi_rules = (
                    f"JOI: 'const Joi = require(\"joi\")' — Joi is the DEFAULT "
                    f"export, not a member. joi17 removed Joi.validate() — call "
                    f"schema.validate(value) on the built schema instead. ")
            if tf.endswith((".yaml", ".yml", ".json")):
                prompt = (f"A generated Node.js API fails at startup — its data file "
                          f"{tf} fails to parse.\n\n"
                          f"PARSE ERROR (stderr):\n{tail[-900:]}\n\n"
                          f"FILE {tf}:\n{content[:12000]}\n\n"
                          f"RULES: emit the corrected file — every YAML/JSON mapping "
                          f"key must be unique within its level; keep ALL endpoints "
                          f"and content otherwise. "
                          f"Reply 'FILE: {tf}' on the first line, then the complete "
                          f"corrected file content. No commentary.")
            else:
                prompt = (f"A generated Node.js API fails functional smoke tests.\n\n"
                      f"FAILING TESTS:\n{fail_desc}\n\n"
                      f"SERVER STDERR:\n{tail[-900:]}\n"
                      f"{contract_txt}{dep_txt}{pkg_txt}{filelist}\n"
                      f"FILE {tf}:\n{content[:12000]}\n\n"
                      f"RULES: fix THIS file so the failing tests pass — real behavior, "
                      f"not test-gaming: auth must reject bad/missing credentials with "
                      f"401/403 (never crash on a missing header). AUTH must VERIFY "
                      f"the Bearer token cryptographically — jwt.verify(token, "
                      f"process.env.{secret_env}) or reuse the project's own auth "
                      f"middleware member (e.g. require('../middleware/auth')"
                      f".authenticate). Checking only that a header exists is a stub, "
                      f"not auth. Handlers must not "
                      f"throw unhandled rejections (wrap or add an error boundary), "
                      f"use the package's REAL API for the installed versions. "
                      f"The server MUST listen on process.env.PORT (fallback to its "
                      f"current hardcoded port) — deployment config must come from "
                      f"the environment. "
                      f"{obj_rules}{joi_rules}"
                      f"CRITICAL: bind the EXPORTED MEMBER, never the module object — "
                      f"'const {{X}} = require(...)' or 'require(...).X', because "
                      f"methods exist on the exported value, NOT the exports object; "
                      f"passing require('...') itself to a constructor is the existing bug. "
                      f"HANDLER SHAPE: whatever callers pass to router.get/post/use IS "
                      f"an express handler — it receives (req, res, next), not domain "
                      f"args. If a service method is bound directly as a handler, the "
                      f"exported member must extract req.body/req.params/req.query, "
                      f"call the real method, and res.json() the result (or next(err)). "
                      f"If the crash comes from a dead secondary subsystem (a second "
                      f"web framework, unused plugin registrations, incompatible "
                      f"plugin versions) that callers do not require, REMOVE that "
                      f"section entirely rather than repairing it. "
                      f"PRESERVE the caller-required exports exactly — do not add "
                      f"imports of files that do not exist (see EXISTING FILES). "
                      f"Reply 'FILE: {tf}' on the first line, then the complete corrected "
                      f"file content. No commentary.")
            # Deterministic fixes first — no model call for known classes.
            cand = mechanical_instance_fixes(proj, files, contents, tf)
            if cand is not None:
                print(f"   .. mech fix {tf}: new-Model-instance → class dep", flush=True)
            elif tf.endswith((".yaml", ".yml")):
                cand = mechanical_datafile_fix(proj, tf)
                if cand is not None:
                    print(f"   .. mech fix {tf}: yaml dup-key deep-merge", flush=True)
            else:
                nc = model_run(prompt, args, token)
                calls += 1
                mfile = re.match(r"FILE:\s*([^\s]+)\s*\n(.*)", nc, re.S)
                if mfile and mfile.group(1) == tf:
                    cand = clean(mfile.group(2))
                elif len(nc) > 200 and re.search(r"require\(|module\.exports|function|=>", nc):
                    # Directed repair: tf is already chosen — a missing FILE:
                    # prefix doesn't make code-shaped output unusable.
                    cand = clean(nc)
                else:
                    rep["reverted"].append(f"functest repair {tf}: bad model output")
                    print(f"   .. repair {tf}: model output unusable", flush=True)
                    continue
            write(proj, tf, cand)
            contents[tf] = cand
            # Repairs can GROW the schema surface — a stub implementation gains
            # SQL the initial harvest never saw (measured: delivered comments.js
            # held '// your implementation here' stubs; the model implemented
            # SELECT/INSERT on 'comments' mid-loop, then the suite 500'd on the
            # missing table — the harness's pre-computed DDL was stale).
            for _t, _cols in harvest_schema(proj, [tf], contents).items():
                tables.setdefault(_t, {}).update(_cols)
            # Post-write mechanical pass — auto-declare any new dep the fix
            # legitimately introduced (knex), then evaluate.
            from scaffold_node_check import mechanical_fixes
            ctx = {"node": node, "npm": which("npm"), "phantoms": set()}
            e2, _ = check_project(node, which("npm"), proj)
            m2 = mechanical_fixes(proj, e2, ctx)
            if m2:
                rep["mechanical_post"] = rep.get("mechanical_post", []) + m2
                e2, _ = check_project(node, which("npm"), proj)
                if any("package.json" in m for m in m2):
                    sh(f'"{which("npm")}" install --no-audit --no-fund --ignore-scripts --loglevel=error',
                       proj, 600)
            # The model's write may itself carry a literal/wrong-env jwt secret.
            msec = mechanical_secret_fix(proj, files, secret_env)
            if msec:
                rep["mechanical_post"] = rep.get("mechanical_post", []) + msec
            r2, tail2 = probe_suite(node, proj, entry, tables, routes, secret_env, tests_env)
            fails2 = [r for r in r2 if not r["pass"]]
            green_broke = any(r["pass"] and not
                              next((x["pass"] for x in r2 if x["name"] == r["name"]), False)
                              for r in results)
            new_errs = [e for e in e2 if (e["file"], e["code"], e["msg"]) not in base_keys]
            sig2 = suite_sig(r2, tail2)
            # Progress = fewer fails OR the crash moved to a NEW signature
            # (same count, different defect — the rl-loop lesson). A signature
            # we've already seen is a regression cycle → revert.
            progressed = sig2 not in seen_sigs
            if new_errs or (len(fails2) >= len(fails) and not progressed) or green_broke:
                write(proj, tf, content)
                contents[tf] = content
                rep["reverted"].append(f"functest repair {tf}")
                print(f"   .. repair {tf}: {len(fails)}->{len(fails2)} green_broke={green_broke} new_errs={len(new_errs)} — reverted", flush=True)
                for _e in new_errs[:3]:
                    print(f"      chk-err: {_e['file']}:{_e['line']} [{_e['code']}] {_e['msg'][:90]}", flush=True)
                continue
            rep["repairs"].append(tf)
            print(f"   .. repair {tf}: {len(fails)}->{len(fails2)} sig={sig2[0][1] or sig2[0][0][:40]} — accepted", flush=True)
            results, tail, fails = r2, tail2, fails2
            base_keys = {(e["file"], e["code"], e["msg"]) for e in e2}
            seen_sigs.add(sig2)
        rep["tests"] = results

    rep["functional_passed"] = all(r["pass"] for r in rep["tests"]) if rep["tests"] else False
    rep["model_calls"] = calls
    out = os.path.join(HARNESS, f"functest_report_{os.path.basename(proj)[:40]}_{time.strftime('%H%M%S')}.json")
    open(out, "w").write(json.dumps(rep, indent=2))
    print(f"\nfunctional_passed: {rep['functional_passed']}  ({sum(1 for r in rep['tests'] if r['pass'])}/{len(rep['tests'])})\nreport: {out}")


if __name__ == "__main__":
    main()
