"""
scaffold_node_check.py — Node.js toolchain validation + bounded repair lane.

Sibling of scaffold_repair.py (Flutter). For gen_node-api and any node-shaped
scaffold: validates with real toolchain checks, repairs with mechanical fixes +
bounded model calls (strict-improvement, revert otherwise), resolves deps with
npm, and writes repair_report_node_<stamp>.json for the build agent.

Checks (each produces {file,line,code,msg} diagnostics):
  syntax_error            node --check per .js/.cjs/.mjs (ESM-aware)
  missing_local_import    require()/import of a ./relative path that resolves nowhere
  relative_lacks_prefix   bare specifier that resolves under the project root
                          (model forgot './' — deterministic rewrite)
  undeclared_dependency   bare specifier not in builtins and not in package.json deps
  missing_export          destructured import of a name the target's enumerable
                          exports don't provide (routes -> controllers contract)
  missing_manifest        no package.json
  invalid_manifest_json   package.json doesn't parse
  invalid_manifest_name   package.json name missing/illegal
  missing_entry           no resolvable main and no conventional entry file

Mechanical fixes (before model): `require "x"` -> `require("x")`, missing
manifest synthesis, undeclared deps -> dependencies:"*", entry/main repair,
missing-'./' rewrite. Model repair: per-file rewrite + missing-file synthesis
kept ONLY if total error count drops.

Install evidence: `npm install --no-audit --no-fund --ignore-scripts` initial
+ final — invented package names fail resolution honestly.

Report mirrors repair_report_*.json: {source, workdir, model, passes,
model_calls, repaired, reverted, mechanical, initial_errors, final_errors,
final_error_list, install, entry_point, manifest_valid}.
"""
import argparse, glob, hashlib, json, os, re, shutil, subprocess, sys, time

CHECK_VERSION = "node-check-1.2"
try: sys.stdout.reconfigure(encoding="utf-8", errors="replace"); sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception: pass
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scaffold_repair import req, sh, clean  # noqa

def which(x):
    import shutil as _sh
    return _sh.which(x)

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
JS_EXT = (".js", ".cjs", ".mjs")
ENTRY_CANDIDATES = ("index.js", "server.js", "app.js", "src/index.js",
                    "src/server.js", "src/app.js", "main.js")
# Repair ordering: callees before callers — routes depend on controllers,
# index depends on everything.
TIERS = [
    ("package.json", 0),
    ("model", 1), ("db", 1), ("config", 1), ("lib", 1), ("util", 1),
    ("service", 2), ("controller", 2), ("middleware", 2), ("helper", 2),
    ("route", 3), ("handler", 3),
    ("index.js", 4), ("server.js", 4), ("app.js", 4), ("main.js", 4),
    ("test", 5), ("spec", 5),
]


def tier(path):
    p = path.replace("\\", "/").lower()
    for pref, t in TIERS:
        if pref in p:
            return t
    return 2


def js_files(proj):
    out = []
    for root, dns, fns in os.walk(proj):
        dns[:] = [d for d in dns if d not in ("node_modules", ".git", "dist", "build")]
        for fn in fns:
            if fn.endswith(JS_EXT):
                out.append(os.path.relpath(os.path.join(root, fn), proj).replace("\\", "/"))
    return sorted(out)


def read(proj, rel):
    try:
        return open(os.path.join(proj, rel), encoding="utf-8", errors="replace").read()
    except Exception:
        return ""


def write(proj, rel, content):
    dest = os.path.join(proj, rel)
    os.makedirs(os.path.dirname(dest) or proj, exist_ok=True)
    open(dest, "w", encoding="utf-8").write(content)


def strip_comments(src):
    """Remove /* */ blocks and whole-line // comments. Inline // is left —
    conservative: a `//` inside a string/URL is too common to strip safely."""
    src = re.sub(r"/\*[\s\S]*?\*/", "", src)
    src = re.sub(r"^[ \t]*//[^\n]*", "", src, flags=re.M)
    return src


_BUILTINS = None
def builtins_set(node):
    global _BUILTINS
    if _BUILTINS is None:
        rc, out = sh(f'"{node}" -p "JSON.stringify(require(\'module\').builtinModules)"', HERE, 60)
        try:
            ms = json.loads(out.strip()) if rc == 0 else []
        except Exception:
            ms = []
        _BUILTINS = set(ms) | {m.split("/")[0] for m in ms if "/" in m}
        _BUILTINS |= {f"node:{m}" for m in list(_BUILTINS)}
    return _BUILTINS


def has_esm_syntax(content):
    return bool(re.search(r"^\s*(import\s|export\s)", strip_comments(content), re.M))


def _run_check(node, check_path, cwd):
    rc, out = sh(f'"{node}" --check "{check_path}"', cwd, 60)
    if rc == 0:
        return None
    line = 1
    m = re.search(r":(\d+)\s*$", (out.strip().splitlines() or [""])[0])
    if m:
        line = int(m.group(1))
    mm = re.search(r"(SyntaxError|ReferenceError|TypeError|Error):\s*(.+)", out)
    msg = mm.group(2).strip() if mm else ((out.strip().splitlines() or [f"node --check rc={rc}"])[-1][:200])
    return line, msg


def node_check_file(node, proj, rel, content, pkg_type):
    """node --check one file -> (line, msg, code) or None when clean.
    .mjs always ESM; .cjs always CJS; .js follows package.json type. A .js file
    carrying top-level ESM syntax inside a CJS package parses under neither
    goal at runtime — reported as esm_in_cjs (repairable: rewrite to require or
    set type:module), distinct from a plain syntax error."""
    fp = os.path.join(proj, rel)
    as_esm = rel.endswith(".mjs") or (rel.endswith(".js") and pkg_type == "module")
    if as_esm and not rel.endswith(".mjs"):
        tmp = fp + ".mjs_twin.mjs"
        open(tmp, "w", encoding="utf-8").write(content)
        try:
            r0 = _run_check(node, tmp, proj)
        finally:
            if os.path.isfile(tmp):
                os.remove(tmp)
        return (r0[0], r0[1], "syntax_error") if r0 else None
    r = _run_check(node, fp, proj)
    if r is None:
        return None
    if rel.endswith(".js") and pkg_type != "module" and has_esm_syntax(content):
        # Maybe it's clean ESM trapped in a CJS package — check as .mjs to see.
        tmp = fp + ".mjs_twin.mjs"
        open(tmp, "w", encoding="utf-8").write(content)
        try:
            r2 = _run_check(node, tmp, proj)
        finally:
            if os.path.isfile(tmp):
                os.remove(tmp)
        if r2 is None:
            return (1, "file uses top-level ESM (import/export) but the package is "
                       "CommonJS — convert to require()/module.exports or set type:module",
                    "esm_in_cjs")
        return (r2[0], r2[1], "syntax_error")
    return (r[0], r[1], "syntax_error")


IMPORT_RES = [
    re.compile(r"\brequire\s*\(\s*(['\"`])([^'\"`]+)\1"),
    re.compile(r"\bfrom\s+(['\"])([^'\"]+)\1"),
    re.compile(r"\bimport\s*\(\s*(['\"])([^'\"]+)\1"),
    re.compile(r"\bimport\s+(['\"])([^'\"]+)\1"),
    re.compile(r"\bexport\s+[^'\"]*?\bfrom\s+(['\"])([^'\"]+)\1"),
]
DESTRUCT_RE = [
    re.compile(r"(?:const|let|var)\s*\{([^}]*)\}\s*=\s*require\s*\(\s*(['\"])([^'\"]+)\2"),
    re.compile(r"\bimport\s*\{([^}]*)\}\s*from\s+(['\"])([^'\"]+)\2"),
]


def resolve_local(proj, from_file, spec):
    """Resolve a ./relative specifier against the importer's dir. Returns the
    project-relative resolved path or None."""
    base = os.path.dirname(from_file)
    cand = os.path.normpath(os.path.join(base, spec)).replace("\\", "/")
    if cand.startswith(".."):
        return None
    for c in (cand, cand + ".js", cand + ".cjs", cand + ".mjs", cand + ".json",
              cand + "/index.js", cand + "/index.cjs", cand + "/index.mjs"):
        if os.path.isfile(os.path.join(proj, c)):
            return c
    return None


def resolve_root_relative(proj, spec):
    """Bare specifier that actually names a project file (missing './')."""
    cand = spec.lstrip("/").replace("\\", "/")
    for c in (cand, cand + ".js", cand + ".json", cand + "/index.js"):
        if os.path.isfile(os.path.join(proj, c)):
            return c
    return None


def export_names(content):
    """Enumerable exports or None when opaque (module.exports = <expr>).
    CJS: module.exports = {a,b,c} | exports.x = | module.exports.x =
    ESM: export const/function/class x | export {a,b} | export default."""
    cjs_obj = re.search(r"module\.exports\s*=\s*\{([^}]*)\}", content)
    if cjs_obj:
        names = set()
        for part in cjs_obj.group(1).split(","):
            part = part.strip()
            if not part:
                continue
            m = re.match(r"(?:[\w$]+|['\"][^'\"]+['\"])\s*:?\s*$", part)
            m2 = re.match(r"([\w$]+|['\"]([^'\"]+)['\"])\s*:", part)
            if m2:
                names.add(m2.group(2) or m2.group(1))
            elif m:
                names.add(part.strip("'\""))
        names |= set(re.findall(r"exports\.([\w$]+)\s*=", content))
        names |= set(re.findall(r"module\.exports\.([\w$]+)\s*=", content))
        return names
    if re.search(r"module\.exports\s*=", content):
        # assignments like module.exports.foo = ... are enumerable even with
        # an opaque base expression — collect them; if the base is a bare
        # identifier we can't enumerate, still treat found names as the set.
        names = set(re.findall(r"module\.exports\.([\w$]+)\s*=", content))
        names |= set(re.findall(r"exports\.([\w$]+)\s*=", content))
        base = re.search(r"module\.exports\s*=\s*([\w$]+)\s*;", content)
        if base and not names:
            return None  # opaque — module.exports = SomeIdentifier
        return names
    names = set(re.findall(r"export\s+(?:async\s+)?(?:const|let|var|function|class)\s+([\w$]+)", content))
    for blk in re.findall(r"export\s*\{([^}]*)\}", content):
        for n in blk.split(","):
            n = n.strip()
            if n:
                names.add(n.split(" as ")[-1].strip())
    if re.search(r"export\s+default\b", content):
        names.add("default")
    return names if names else (set() if re.search(r"\bexport\b", content) else None)


def load_manifest(proj):
    p = os.path.join(proj, "package.json")
    if not os.path.isfile(p):
        return None, "missing"
    try:
        d = json.loads(open(p, encoding="utf-8", errors="replace").read())
        return (d if isinstance(d, dict) else None), ("ok" if isinstance(d, dict) else "bad_shape")
    except Exception:
        return None, "bad_json"


def declared_deps(mani):
    deps = set()
    for k in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        v = (mani or {}).get(k) or {}
        if isinstance(v, dict):
            deps |= set(v)
    return deps


def imported_pkg_roots(proj, mani):
    """Package roots actually referenced: bare specifiers in code files plus
    anything the package.json scripts invoke (jest, nodemon, tsc, ts-node...).
    A declared dep outside this set is a dead declaration — it can only hurt
    resolution (e.g. a hostile transitive tree like jest-preset-ts → Angular)."""
    roots = set()
    for rel in js_files(proj):
        src = strip_comments(read(proj, rel))
        for rx in IMPORT_RES:
            for m in rx.finditer(src):
                spec = m.group(2)
                if spec.startswith(("./", "../", "node:")) or spec in (".", ".."):
                    continue
                root = "/".join(spec.split("/")[:2]) if spec.startswith("@") else spec.split("/")[0]
                if root:
                    roots.add(root)
    scripts = (mani or {}).get("scripts") or {}
    script_text = " ".join(str(v) for v in scripts.values() if isinstance(v, str))
    # Map common script commands to their providing package.
    cmd_map = {"jest": "jest", "mocha": "mocha", "nodemon": "nodemon",
               "ts-node": "ts-node", "tsx": "tsx", "tsc": "typescript",
               "eslint": "eslint", "prettier": "prettier", "babel": "@babel/cli",
               "webpack": "webpack", "vite": "vite", "next": "next",
               "pm2": "pm2", "supertest": "supertest"}
    for cmd, pkg in cmd_map.items():
        if re.search(rf"(?<![\w-]){re.escape(cmd)}(?![\w-])", script_text):
            roots.add(pkg)
    # node -r/--require/--import preloads (dotenv/config, reflect-metadata...).
    for m in re.finditer(r"(?:-r|--require|--import)\s+([^\s;&|]+)", script_text):
        spec = m.group(1).strip("'\"")
        if spec and not spec.startswith(("./", "../")):
            root = "/".join(spec.split("/")[:2]) if spec.startswith("@") else spec.split("/")[0]
            if root:
                roots.add(root)
    return roots


def check_project(node, npm, proj, phantoms=None):
    """Full validation pass. Returns (errs, warns)."""
    phantoms = phantoms or set()
    errs = []
    mani, mani_state = load_manifest(proj)
    pkg_type = str((mani or {}).get("type") or "").lower()
    deps = declared_deps(mani)
    builtins = builtins_set(node)
    files = js_files(proj)
    contents = {f: read(proj, f) for f in files}

    # Manifest gates first — install + entry checks depend on it.
    if mani_state == "missing":
        errs.append({"file": "package.json", "line": 1, "code": "missing_manifest",
                     "msg": "package.json not present in the scaffold"})
    elif mani_state in ("bad_json", "bad_shape"):
        errs.append({"file": "package.json", "line": 1, "code": "invalid_manifest_json",
                     "msg": "package.json does not parse as a JSON object"})
    else:
        nm = str(mani.get("name") or "")
        if not re.match(r"^(?:@[\w.-]+/)?[a-z0-9._-]+$", nm):
            errs.append({"file": "package.json", "line": 1, "code": "invalid_manifest_name",
                         "msg": f"package.json name '{nm}' is missing or not a valid npm package name"})

    for rel in files:
        content = contents[rel]
        chk = node_check_file(node, proj, rel, content, pkg_type)
        if chk:
            errs.append({"file": rel, "line": chk[0], "code": chk[2], "msg": chk[1][:220]})

    # Import graph — only over files whose own syntax parses (a broken file's
    # imports are unreliable; its syntax error already covers repair).
    clean_files = {f for f in files if not any(e["file"] == f and e["code"] == "syntax_error" for e in errs)}
    exports_cache = {}

    for rel in sorted(clean_files):
        src = strip_comments(contents[rel])
        specs = []
        for rx in IMPORT_RES:
            specs += [(m.group(2), m.start()) for m in rx.finditer(src)]
        for spec, _pos in specs:
            if spec.startswith(("node:",)):
                continue
            if spec.startswith(("./", "../")) or spec in (".", ".."):
                tgt = resolve_local(proj, rel, spec)
                if not tgt:
                    line = src[:_pos].count("\n") + 1
                    errs.append({"file": rel, "line": line, "code": "missing_local_import",
                                 "msg": f"cannot resolve '{spec}' — no such file in the project"})
                    continue
                # Destructured-import vs target export surface.
                for dx in DESTRUCT_RE:
                    for dm in dx.finditer(src):
                        if dm.group(3) != spec:
                            continue
                        wanted = [n.strip().split(" as ")[0].strip() for n in dm.group(1).split(",") if n.strip()]
                        wanted = [re.sub(r"[^A-Za-z0-9_$].*$", "", n) for n in wanted]
                        if tgt not in exports_cache:
                            exports_cache[tgt] = export_names(read(proj, tgt))
                        en = exports_cache[tgt]
                        if en is None:
                            continue
                        missing = [n for n in wanted if n and n not in en]
                        if missing:
                            errs.append({"file": tgt, "line": 1, "code": "missing_export",
                                         "msg": f"'{rel}' destructures {missing} — not exported by this module"})
            else:
                if spec in builtins:
                    continue
                rr = resolve_root_relative(proj, spec)
                if rr:
                    errs.append({"file": rel, "line": src[:_pos].count("\n") + 1,
                                 "code": "relative_lacks_prefix",
                                 "msg": f"'{spec}' resolves to project file '{rr}' — should be './'-relative"})
                    continue
                root_pkg = "/".join(spec.split("/")[:2]) if spec.startswith("@") else spec.split("/")[0]
                if root_pkg in phantoms:
                    errs.append({"file": rel, "line": src[:_pos].count("\n") + 1,
                                 "code": "phantom_dependency",
                                 "msg": f"package '{spec}' does not exist on the npm registry (verified) — "
                                        f"rewrite this file to not require it (real alternative or inline logic)"})
                elif root_pkg not in deps:
                    errs.append({"file": "package.json", "line": 1, "code": "undeclared_dependency",
                                 "msg": f"'{spec}' imported by {rel} but '{root_pkg}' is not declared"})

    # Entry point — package.json main or a conventional entry must exist.
    if mani_state == "ok":
        main_f = str(mani.get("main") or "")
        entry = None
        if main_f:
            entry = resolve_root_relative(proj, main_f)
        if not entry:
            entry = next((c for c in ENTRY_CANDIDATES if os.path.isfile(os.path.join(proj, c))), None)
        if not entry:
            errs.append({"file": "package.json", "line": 1, "code": "missing_entry",
                         "msg": "no resolvable 'main' and no conventional entry (index/server/app).js"})
    return errs, 0


def fix_require_quotes(proj, rel, content):
    """`require "x"` / `require 'x'` (no parens) -> require("x"). The M5.4
    artifact shipped three of these — always a syntax error, deterministic fix."""
    def rep(m):
        return f'require("{m.group(2)}")'
    return re.sub(r"\brequire\s+(['\"])([^'\"\n]+)\1(?!\s*\()", rep, content)


_CODE_START = re.compile(
    r"^\s*(//|/\*|\*|#!|'use strict'|\"use strict\"|const\b|let\b|var\b|import\b|"
    r"export\b|require\b|module\.|exports\.|function\b|async\b|class\b|if\b|for\b|"
    r"while\b|return\b|try\b|switch\b|describe\b|it\b|test\b|expect\b|before\b|"
    r"after\b|router\.|app\.|process\.|console\.)")


def strip_prose_wrapper(content):
    """Generation leaked a conversational response into the file body —
    leading prose line(s), a ```javascript fence, trailing prose. Extract the
    fenced block; else drop lines up to the first that begins like code.
    Only applied to files that already have a syntax_error, so a bad strip
    can never regress a working file (worst case: error remains)."""
    m = re.search(r"```(?:javascript|js|jsx|ts|typescript|node)?\s*\n(.*?)```",
                  content, re.S)
    if m:
        return m.group(1).strip("\n") + "\n"
    lines = content.splitlines()
    for i, l in enumerate(lines):
        if _CODE_START.match(l):
            return "\n".join(lines[i:]) + "\n"
    return None


_PHANTOM_CACHE = {}
def is_phantom(npm, name):
    """Registry-verified phantom — the model invented a package that 404s."""
    if name not in _PHANTOM_CACHE:
        rc, _ = sh(f'"{npm}" view "{name}" version', HERE, 60)
        _PHANTOM_CACHE[name] = rc != 0
    return _PHANTOM_CACHE[name]


_RANGE_CACHE = {}
def range_resolves(npm, name, rng):
    """Does name@range resolve to a published version? Catches the second
    invented-manifest class: real package, hallucinated version (^3.26.19 on
    @types/helmet — the package exists, that version never did)."""
    key = f"{name}@{rng}"
    if key not in _RANGE_CACHE:
        rc, out = sh(f'"{npm}" view "{key}" version', HERE, 60)
        _RANGE_CACHE[key] = rc == 0 and bool(out.strip()) and "error" not in out.splitlines()[0].lower()
    return _RANGE_CACHE[key]


def correct_import_path(proj, rel, spec):
    """missing_local_import rescue — search the project for the spec's path
    suffix; if exactly one file matches, return the correct ./relative spec.
    Catches the generated-code 'wrong depth' bug ('../src/index' from
    src/test/ meaning '../index') — rewriting the importer beats synthesizing
    a src/src/ shim. Guards: the importer is never a candidate (self-import
    is not a fix), and multi-segment specs only accept a two-segment suffix
    match ('controllers/comments' must land under a real controllers/ dir —
    a bare-basename match to a sibling route would redirect the import to
    the wrong module)."""
    segs = [s for s in spec.split("/") if s not in (".", "..")]
    if not segs:
        return None
    tails = [min(2, len(segs))] if len(segs) >= 2 else [1]
    cands = []
    for tail_n in tails:
        suffix = "/".join(segs[-tail_n:])
        cands = []
        for root, dns, fns in os.walk(proj):
            dns[:] = [d for d in dns if d != "node_modules" and not d.startswith(".")]
            for fn in fns:
                if not fn.endswith(JS_EXT):
                    continue
                full = os.path.relpath(os.path.join(root, fn), proj).replace("\\", "/")
                if full == rel:
                    continue  # never correct an import to the importing file
                stem = suffix if suffix.endswith(JS_EXT) else suffix + ".js"
                if full == stem or full.endswith("/" + stem):
                    cands.append(full)
        cands = sorted(set(cands))
        if len(cands) == 1:
            break
    if len(cands) != 1:
        return None
    tgt = cands[0]
    base = os.path.dirname(rel)
    relp = os.path.relpath(os.path.join(proj, tgt), os.path.join(proj, base)).replace("\\", "/")
    if not relp.startswith("."):
        relp = "./" + relp
    # Strip the extension only when the original spec didn't carry one —
    # require('./x') and require('./x.js') are equivalent.
    return re.sub(r"\.(js|cjs|mjs)$", "", relp) if not spec.endswith(JS_EXT) else relp


def mechanical_fixes(proj, errs, ctx):
    """Deterministic transforms. Returns list of applied fix descriptions."""
    node, npm, phantoms = ctx["node"], ctx["npm"], ctx["phantoms"]
    applied = []
    mani, mani_state = load_manifest(proj)

    # Registry-verified phantoms declared in package.json — remove them; the
    # importer files pick up phantom_dependency errors next check and get
    # model-repaired (the same strip-and-redirect rule as pub phantoms).
    if mani_state == "ok":
        changed = False
        for k in ("dependencies", "devDependencies"):
            deps_obj = mani.get(k) or {}
            for name in list(deps_obj):
                if name in phantoms or is_phantom(npm, name):
                    phantoms.add(name)
                    del deps_obj[name]
                    changed = True
                    applied.append(f"package.json: removed phantom dep {name} (not on npm)")
                else:
                    rng = str(deps_obj.get(name) or "")
                    if rng and rng not in ("*", "latest") and not range_resolves(npm, name, rng):
                        deps_obj[name] = "*"
                        changed = True
                        applied.append(f"package.json: {name}@{rng} -> * (range resolves to no published version)")
        if changed:
            write(proj, "package.json", json.dumps(mani, indent=2))

    # Missing manifest -> synthesize a minimal valid one.
    if mani_state == "missing":
        entry = next((c for c in ENTRY_CANDIDATES if os.path.isfile(os.path.join(proj, c))), "src/index.js")
        name = re.sub(r"[^a-z0-9._-]+", "-", os.path.basename(proj).lower())[:50] or "generated-api"
        write(proj, "package.json", json.dumps({
            "name": name, "version": "1.0.0", "private": True,
            "description": "Generated API scaffold", "main": entry,
            "scripts": {"start": f"node {entry}"},
            "dependencies": {}, "devDependencies": {}}, indent=2))
        applied.append("package.json synthesized (missing manifest -> minimal valid)")
        mani, mani_state = load_manifest(proj)

    # require "x" no-paren syntax — always wrong, deterministic.
    for rel in js_files(proj):
        c = read(proj, rel)
        fixed = fix_require_quotes(proj, rel, c)
        if fixed != c:
            write(proj, rel, fixed)
            applied.append(f"{rel}: require \"x\" -> require(\"x\")")

    # prose/markdown wrapper leaked into file bodies — extract the fenced
    # block or drop preamble lines. Only on files already flagged syntax_error.
    for e in [e for e in errs if e["code"] == "syntax_error" and e["file"].endswith(".js")]:
        rel = e["file"]
        c = read(proj, rel)
        fixed = strip_prose_wrapper(c)
        if fixed and fixed != c and len(fixed.strip()) > 20:
            write(proj, rel, fixed)
            applied.append(f"{rel}: stripped prose/markdown wrapper")

    # Fence language-marker remnant — a first line like `js // src/foo.js` or a
    # bare `javascript` is the ```lang tag that survived extraction. Parses as
    # a valid identifier expression (node --check green) but crashes at
    # require-time (ReferenceError). First line only, marker token followed by
    # EOL or a line comment — a real first line of code cannot match this.
    for rel in js_files(proj):
        c = read(proj, rel)
        m = re.match(r"[ \t]*(?:js|javascript|ts|typescript|jsx|tsx|node)([ \t]+//[^\n]*)?[ \t]*\n", c)
        if m:
            write(proj, rel, (m.group(1).lstrip() + "\n" if m.group(1) else "") + c[m.end():])
            applied.append(f"{rel}: dropped fence language-marker line")

    # invalid name -> sanitize.
    if mani_state == "ok":
        nm = str(mani.get("name") or "")
        if not re.match(r"^(?:@[\w.-]+/)?[a-z0-9._-]+$", nm):
            mani["name"] = re.sub(r"[^a-z0-9._-]+", "-", nm.lower()).strip("-")[:50] or "generated-api"
            write(proj, "package.json", json.dumps(mani, indent=2))
            applied.append(f"package.json name sanitized -> {mani['name']}")

    # Import path correction — 'wrong depth' relative specs fixed by
    # rewriting the importer to the real file (before any file synthesis).
    for e in [e for e in errs if e["code"] == "missing_local_import"]:
        rel = e["file"]
        spec_m = re.search(r"'([^']+)'", e["msg"])
        if not spec_m or not os.path.isfile(os.path.join(proj, rel)):
            continue
        spec = spec_m.group(1)
        fixed_spec = correct_import_path(proj, rel, spec)
        if not fixed_spec or fixed_spec == spec:
            continue
        c = read(proj, rel)
        nc = re.sub(r"(\brequire\s*\(\s*|from\s+|\bimport\s*\(\s*)(['\"`])" + re.escape(spec) + r"\2",
                    lambda m: m.group(1) + m.group(2) + fixed_spec + m.group(2), c)
        if nc != c:
            write(proj, rel, nc)
            applied.append(f"{rel}: '{spec}' -> '{fixed_spec}' (import path correction)")

    # bare-specifier-meant-relative: rewrite to the correct ./ path.
    for e in [e for e in errs if e["code"] == "relative_lacks_prefix"]:
        rel, spec = e["file"], re.search(r"'([^']+)'", e["msg"]).group(1)
        rr = resolve_root_relative(proj, spec)
        if not rr:
            continue
        c = read(proj, rel)
        base = os.path.dirname(rel)
        relp = os.path.relpath(os.path.join(proj, spec), os.path.join(proj, base)).replace("\\", "/")
        if not relp.startswith("."):
            relp = "./" + relp
        nc = re.sub(r"(\brequire\s*\(\s*|from\s+|\bimport\s*\(\s*)(['\"`])" + re.escape(spec) + r"\2",
                    lambda m: m.group(1) + m.group(2) + relp + m.group(2), c)
        if nc != c:
            write(proj, rel, nc)
            applied.append(f"{rel}: '{spec}' -> '{relp}'")

    # undeclared deps -> declare "*" (npm install verifies existence).
    undecl = [e for e in errs if e["code"] == "undeclared_dependency"]
    if undecl and mani_state == "ok":
        deps_obj = mani.setdefault("dependencies", {})
        dev_obj = mani.setdefault("devDependencies", {})
        for e in undecl:
            spec_m = re.search(r"'([^']+)' imported by", e["msg"])
            if not spec_m:
                continue
            name = spec_m.group(1)
            root = "/".join(name.split("/")[:2]) if name.startswith("@") else name.split("/")[0]
            if root in deps_obj or root in dev_obj:
                continue
            if root in phantoms or is_phantom(npm, root):
                phantoms.add(root)  # never declare a verified phantom —
                continue            # the importer gets phantom_dependency instead
            importer_test = bool(re.search(r"(test|spec)", e["msg"], re.I))
            (dev_obj if importer_test else deps_obj)[root] = "*"
            applied.append(f"package.json: declared {root}@* ({'dev' if importer_test else 'runtime'} dep)")
        write(proj, "package.json", json.dumps(mani, indent=2))

    # Dead devDeps — declared but never imported and not referenced by
    # scripts. Dead declarations can only hurt resolution (a real-but-hostile
    # tree like jest-preset-ts -> Angular can stall npm install indefinitely).
    # Runtime deps are left alone here; prune_dead_deps() handles them only as
    # install-failure remediation.
    if mani_state == "ok" and js_files(proj):
        used = imported_pkg_roots(proj, mani)
        dev_obj = mani.get("devDependencies")
        if isinstance(dev_obj, dict):
            dead = [d for d in list(dev_obj) if d not in used]
            for d in dead:
                dev_obj.pop(d)
                applied.append(f"package.json: pruned dead devDep {d} (no importer, no script use)")
            if dead:
                write(proj, "package.json", json.dumps(mani, indent=2))

    # main points nowhere but a conventional entry exists -> repoint.
    if mani_state == "ok" and any(e["code"] == "missing_entry" for e in errs):
        main_f = str(mani.get("main") or "")
        if main_f and not resolve_root_relative(proj, main_f):
            alt = next((c for c in ENTRY_CANDIDATES if os.path.isfile(os.path.join(proj, c))), None)
            if alt:
                mani["main"] = alt
                write(proj, "package.json", json.dumps(mani, indent=2))
                applied.append(f"package.json main -> {alt}")
    return applied


def digest_js(path, content):
    """Sibling-declaration digest for JS files — what the repair prompt needs."""
    keep = []
    for l in content.splitlines():
        s = l.strip()
        if s.startswith(("require(", "const ", "let ", "var ", "module.exports", "exports.",
                         "export ", "import ", "function ", "async function ", "class ",
                         "router.", "app.", "//")):
            keep.append(s)
        elif re.match(r"^(async\s+)?[\w$]+\s*\(", s):
            keep.append(s)
    return f"{path} — " + " | ".join(keep)[:400]


def model_run(prompt, args, token):
    s, r = req("POST", "/api/make/model/run",
               {"prompt": prompt, "model": args.model, "maxTokens": 4096}, token=token)
    return clean(r.get("text", "") if s == 200 else "")


def runtime_load(node, proj, entry):
    """Require the entry module, then probe for an actual HTTP listener —
    staying alive proves require() ran, not that a server is serving.
    Outcomes: 'serving' (HTTP response received — any status), 'load_only'
    (module loaded, nothing listens — fine for libraries, not an API),
    'fail' (require crashed / event loop blocked)."""
    # Port the entry is expected to listen on — parse a literal from
    # `...listen(3000` / `listen(PORT, ...)`; env-var ports get set to 3000
    # inside the loader so probe and server agree.
    src = read(proj, entry)
    m_port = re.search(r"\.listen\s*\(\s*(\d{2,5})\b", src)
    port = m_port.group(1) if m_port else "3000"
    loader = os.path.join(proj, "_loadcheck.js")
    try:
        open(loader, "w").write(
            "process.env.PORT = process.env.PORT || " + json.dumps(port) + ";\n"
            "process.env.NODE_ENV = process.env.NODE_ENV || 'test';\n"
            "try { require(process.cwd() + '/' + process.argv[2]); }\n"
            "catch (e) { console.error('LOAD_FAIL', e.message);"
            " (e.stack || '').split('\\n').filter(l => l.includes(process.cwd()))"
            "   .slice(0, 3).forEach(l => console.error('AT', l.trim()));"
            " process.exit(1); }\n"
            "const http = require('http'); let tries = 0;\n"
            "const probe = () => {\n"
            "  const rq = http.get({host:'127.0.0.1', port:Number(process.env.PORT), path:'/', timeout:1200}, res => {\n"
            "    res.resume(); console.error('HTTP_OK', res.statusCode); process.exit(0);\n"
            "  });\n"
            "  rq.on('timeout', () => { rq.destroy(); retry(); });\n"
            "  rq.on('error', retry);\n"
            "};\n"
            "const retry = () => { if (++tries >= 8) { console.error('HTTP_NONE'); process.exit(2); }"
            " setTimeout(probe, 400); };\n"
            "probe();\n")
        rc, out = sh(f'"{node}" _loadcheck.js "{entry}"', proj, 45)
        tail = " | ".join(t.strip() for t in out.strip().splitlines() if t.strip())[:600]
        if rc == 124:
            return "fail", "load timed out (module blocked the event loop)"
        if rc == 0:
            return "serving", tail
        if rc == 2:
            return "load_only", tail
        return "fail", tail
    finally:
        try:
            os.remove(loader)
        except Exception:
            pass


def clean_install_state(proj):
    """Remove half-written install state so a killed npm can't poison the
    next resolution (stale node_modules/.package-lock.json mid-write)."""
    for p in ("node_modules", "package-lock.json"):
        fp = os.path.join(proj, p)
        try:
            if os.path.isdir(fp):
                shutil.rmtree(fp, ignore_errors=True)
            elif os.path.isfile(fp):
                os.remove(fp)
        except Exception:
            pass


def npm_install(npm, proj):
    clean_install_state(proj)
    rc, out = sh(f'"{npm}" install --no-audit --no-fund --ignore-scripts --loglevel=error',
                 proj, 900)
    tail = (out.strip().splitlines() or [""])[-8:]
    return rc, " | ".join(t.strip() for t in tail if t.strip())[:500]


def entry_point(proj, mani):
    main_f = str((mani or {}).get("main") or "")
    if main_f:
        r = resolve_root_relative(proj, main_f)
        if r:
            return r
    return next((c for c in ENTRY_CANDIDATES if os.path.isfile(os.path.join(proj, c))), None)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True, help="extracted scaffold project dir")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--max-passes", type=int, default=4)
    ap.add_argument("--max-calls", type=int, default=30, help="total model calls")
    ap.add_argument("--no-install", action="store_true", help="skip npm install (offline test)")
    args = ap.parse_args()

    src = os.path.abspath(args.dir)
    stamp = time.strftime("%H%M%S")
    proj = os.path.join(HERE, "scaffold_repair", os.path.basename(src) + "_node_" + stamp)
    shutil.copytree(src, proj, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("node_modules", ".git", "dist", "build", "_raw.md"))
    print(f"== workdir {proj}", flush=True)

    s, d = req("POST", "/api/auth/login",
               {"email": os.environ.get("RG_EMAIL", "rgf51795220210@pantherahive.test"),
                "password": os.environ.get("RG_PASSWORD", "Gate1234!")})
    token = d.get("token")
    if not token:
        print("login failed:", s, d); sys.exit(1)

    node = which("node")
    npm = which("npm")
    if not node or not npm:
        print("node/npm not on PATH"); sys.exit(1)
    print(f"node: {node}", flush=True)

    rep = {"source": src, "workdir": proj, "model": args.model,
           "validator": {"check_version": CHECK_VERSION,
                         "check_sha256": hashlib.sha256(
                             open(os.path.abspath(__file__), "rb").read()).hexdigest()[:12]},
           "passes": [], "model_calls": 0, "reverted": [], "repaired": [], "mechanical": []}
    calls = 0
    ctx = {"node": node, "npm": npm, "phantoms": set()}

    mani0, _ = load_manifest(proj)
    rep["package_json_original"] = read(proj, "package.json")[:4000]

    errs, warns = check_project(node, npm, proj, ctx["phantoms"])
    rep["initial_errors"] = len(errs)
    rep["initial_error_list"] = errs
    print(f"== initial check: {len(errs)} errors", flush=True)

    # Always-on mechanical pass — several fixes target defects no checker
    # flags (fence language-marker remnants are syntactically valid; a
    # require-quotes fix can produce a zero-error file). Error-keyed fixes
    # no-op when errs is empty.
    mech0 = mechanical_fixes(proj, errs, ctx)
    if mech0:
        rep["mechanical"] += mech0
        print(f"   .. mechanical (pre-loop): {mech0}", flush=True)
        errs, _ = check_project(node, npm, proj, ctx["phantoms"])

    def eval_after_change(before_n):
        """Recheck + auto-declare any newly introduced deps, then recount.
        A repair that legitimately adds a real dep must count as improvement —
        measure after the mechanical pass, not before it."""
        e2, _ = check_project(node, npm, proj, ctx["phantoms"])
        m2 = mechanical_fixes(proj, e2, ctx)
        if m2:
            rep["mechanical"] += m2
            e2, _ = check_project(node, npm, proj, ctx["phantoms"])
        return e2

    for p in range(1, args.max_passes + 1):
        if not errs:
            break
        print(f"== pass {p}: {len(errs)} errors", flush=True)
        rep["passes"].append({"pass": p, "phase": "start", "errors": len(errs)})

        mech = mechanical_fixes(proj, errs, ctx)
        if mech:
            rep["mechanical"] += mech
            print(f"   .. mechanical: {mech}", flush=True)
            errs, _ = check_project(node, npm, proj, ctx["phantoms"])
            print(f"   .. after mechanical: {len(errs)} errors", flush=True)
            if not errs:
                break

        by_file = {}
        for e in errs:
            by_file.setdefault(e["file"], []).append(e)

        # Synthesize missing local imports — the module callers need, inferred
        # from their call sites (controllers/routes drift: route requires a
        # controller that was never generated). Re-loops within the pass:
        # a synthesized file may legitimately need its own missing sibling
        # (controller -> model), and chain synthesis only proceeds when each
        # link resolves the import that demanded it.
        mani_cur, _ = load_manifest(proj)
        declared = sorted(declared_deps(mani_cur))
        steer = (f"\nDECLARED PACKAGES (require ONLY these + node builtins): "
                 f"{', '.join(declared[:30]) or '(none)'}\n"
                 f"FORBIDDEN — these DO NOT exist on npm, never require them: "
                 f"{', '.join(sorted(ctx['phantoms'])) or '(none)'}\n"
                 f"EXISTING LOCAL FILES (require only paths that exist — "
                 f"anything else must be self-contained in this file):\n"
                 + "\n".join("  " + f for f in js_files(proj)[:24]) + "\n")
        for _synth_round in range(6):
            missing_targets = {}
            for e in [e for e in errs if e["code"] == "missing_local_import"]:
                spec = re.search(r"'([^']+)'", e["msg"]).group(1)
                base = os.path.dirname(e["file"])
                cand = os.path.normpath(os.path.join(base, spec)).replace("\\", "/")
                if not cand.endswith(JS_EXT):
                    cand += ".js"
                missing_targets.setdefault(cand, []).append((e["file"], spec))
            if not missing_targets:
                break
            progress = False
            for tgt, importers in sorted(missing_targets.items())[:8]:
                if calls >= args.max_calls:
                    break
                usage = []
                for imp, spec in importers[:6]:
                    ic = read(proj, imp)
                    for i, l in enumerate(ic.splitlines()):
                        if spec in l:
                            usage.append(f"{imp}:{i+1}: {l.strip()[:140]}")
                    for dm in DESTRUCT_RE[0].finditer(ic):
                        if dm.group(3) == spec:
                            usage.append(f"{imp}: destructures {{{dm.group(1).strip()}}} from this module")
                digests = "\n".join(digest_js(f, read(proj, f)) for f in js_files(proj)[:14])
                prompt = (f"You are creating ONE missing file in a Node.js Express project — callers "
                          f"require '{tgt}' but the file was never generated.\n\n"
                          f"CREATE FILE: {tgt}\n\n"
                          f"HOW CALLERS USE IT:\n" + "\n".join(usage[:40]) + "\n"
                          f"{steer}\n"
                          f"SIBLING DECLARATIONS:\n{digests[:1800]}\n\n"
                          f"RULES: Implement exactly the exports callers use — FULL "
                          f"working logic, not TODO stubs: every exported handler/function "
                          f"must perform its real job and produce a response/return value. "
                          f"CommonJS (require/module.exports) unless siblings use ESM. "
                          f"Output ONLY the complete file content — no fences, no commentary.")
                # Acceptance: the import that demanded this file must be
                # resolved, and any new errors must be CHAINABLE (further
                # missing_local_import the next round can synthesize) — a
                # controller legitimately needing a model is progress.
                imp_files = {i for i, _ in importers}
                def _cand(f, emsg):
                    s = re.search(r"'([^']+)'", emsg).group(1)
                    c = os.path.normpath(os.path.join(os.path.dirname(f), s)).replace("\\", "/")
                    return c if c.endswith(JS_EXT) else c + ".js"
                old_keys = {(e["file"], e["code"], e["msg"]) for e in errs}
                # Model synthesis is high-variance — a bad candidate is removed
                # and retried (bounded) rather than abandoning the target.
                for _attempt in range(3):
                    if calls >= args.max_calls:
                        break
                    nc = model_run(prompt, args, token)
                    calls += 1
                    if len(nc) < 30:
                        rep["reverted"].append(tgt + " (synth: empty model output)")
                        continue
                    write(proj, tgt, nc)
                    e2 = eval_after_change(len(errs))
                    resolved_it = not any(
                        e["file"] in imp_files and e["code"] == "missing_local_import"
                        and _cand(e["file"], e["msg"]) == tgt
                        for e in e2)
                    new_errs = [e for e in e2 if (e["file"], e["code"], e["msg"]) not in old_keys]
                    chainable_only = all(e["code"] == "missing_local_import" for e in new_errs)
                    if not resolved_it or (len(e2) >= len(errs) and not chainable_only):
                        os.remove(os.path.join(proj, tgt))
                        rep["reverted"].append(tgt + " (synthesized, no improvement)")
                        print(f"   .. {tgt}: synth no improvement ({len(errs)}->{len(e2)}) — removed", flush=True)
                        continue
                    rep["repaired"].append(tgt + " (synthesized missing file)")
                    print(f"   .. {tgt}: synthesized -> total {len(errs)}->{len(e2)}", flush=True)
                    errs = e2
                    progress = True
                    break
                rep["passes"].append({"pass": p, "file": tgt + " (synth)", "errors_after": len(errs)})
            if not progress or not errs:
                break
        if not errs:
            break

        # Derived requirements: missing_export errors belong to the callee
        # file but describe caller needs — attach them as REQUIREMENTS.
        targets = sorted({e["file"] for e in errs if e["code"] != "missing_local_import"},
                     key=tier)[:12]
        for target in targets:
            if calls >= args.max_calls:
                print("   !! model-call budget exhausted", flush=True)
                break
            cur = [e for e in errs if e["file"] == target]
            if not cur:
                continue
            content = read(proj, target)
            if target == "package.json" and not content:
                continue
            diags = "\n".join(f"  line {e['line']}: {e['msg']} [{e['code']}]" for e in cur)
            requs = "\n".join(f"  REQUIRED BY CALLERS: {e['msg']}"
                              for e in cur if e["code"] == "missing_export")
            digests = "\n".join(digest_js(f, read(proj, f)) for f in js_files(proj)[:14])
            prompt = (f"Repair ONE file in a generated Node.js project so it passes "
                      f"`node --check` and satisfies its import/export contract.\n\n"
                      f"FILE: {target}\n\nDIAGNOSTICS:\n{diags}\n{requs}\n\n"
                      f"CURRENT CONTENT:\n{content[:8000]}\n\n"
                      f"SIBLING DECLARATIONS:\n{digests[:1600]}\n\n"
                      f"RULES: fix every diagnostic; keep the module's API surface "
                      f"(exports callers use must exist, same names); CommonJS unless "
                      f"the file already uses ESM. Output ONLY the complete corrected "
                      f"file content — no fences, no commentary.")
            nc = model_run(prompt, args, token)
            calls += 1
            if len(nc) < 20 or nc == content:
                rep["reverted"].append(target + " (empty/identical model output)")
                continue
            write(proj, target, nc)
            e2 = eval_after_change(len(errs))
            if len(e2) >= len(errs):
                write(proj, target, content)
                rep["reverted"].append(target)
                print(f"   .. {target}: repair no improvement ({len(errs)}->{len(e2)}) — reverted", flush=True)
            else:
                rep["repaired"].append(target)
                print(f"   .. {target}: repaired -> total {len(errs)}->{len(e2)}", flush=True)
                errs = e2
            rep["passes"].append({"pass": p, "file": target, "errors_after": len(errs)})

    # Dependency resolution — honest evidence, never a gate on generation.
    # Two legs: full install (what the customer runs) and --omit=dev (proves
    # the runtime artifact serves even if a dev-only tree is broken).
    rep["install"] = {}
    if not args.no_install:
        try:
            rc0, tail0 = npm_install(npm, proj)
        except Exception as e:
            rc0, tail0 = 1, f"install invocation error: {e}"
        rep["install"]["final"] = "pass" if rc0 == 0 else f"fail rc={rc0}"
        rep["install"]["tail"] = tail0
        print(f"== npm install: {rep['install']['final']}", flush=True)
        if rc0 != 0:
            # Remediation: prune runtime deps nothing imports (they can only
            # hurt resolution), then retry once. Still failing = real failure.
            mani_r, st_r = load_manifest(proj)
            if st_r == "ok":
                used = imported_pkg_roots(proj, mani_r)
                deps_obj = mani_r.get("dependencies")
                if isinstance(deps_obj, dict):
                    dead = [d for d in list(deps_obj) if d not in used]
                    for d in dead:
                        deps_obj.pop(d)
                    if dead:
                        write(proj, "package.json", json.dumps(mani_r, indent=2))
                        rep["install"]["pruned_dead_deps"] = dead
                        print(f"   .. pruned dead runtime deps {dead}; retrying install", flush=True)
                        try:
                            rc0b, tail0b = npm_install(npm, proj)
                        except Exception as e:
                            rc0b, tail0b = 1, f"install retry error: {e}"
                        rep["install"]["final"] = "pass" if rc0b == 0 else f"fail rc={rc0b}"
                        rep["install"]["tail"] = tail0b
                        print(f"== npm install (retry): {rep['install']['final']}", flush=True)
        clean_install_state(proj)
        try:
            rc1, tail1 = sh(f'"{npm}" install --omit=dev --no-audit --no-fund --ignore-scripts --loglevel=error',
                            proj, 900)
        except Exception as e:
            rc1, tail1 = 1, f"prod install error: {e}"
        rep["install"]["final_prod"] = "pass" if rc1 == 0 else f"fail rc={rc1}"
        rep["install"]["tail_prod"] = " | ".join(
            t.strip() for t in (tail1.strip().splitlines() or [""])[-6:] if t.strip())[:400]
        print(f"== npm install --omit=dev: {rep['install']['final_prod']}", flush=True)
    else:
        rep["install"]["final"] = "skipped"

    # Runtime load smoke — runs against the production dep set installed by
    # the --omit=dev leg. Syntax+install green is not proof the entry module
    # loads (fence-marker remnants crash at require-time).
    rep["runtime_load"] = "skipped"
    mani_rl, st_rl = load_manifest(proj)
    entry_rl = entry_point(proj, mani_rl) if st_rl == "ok" else None
    if rep["install"].get("final_prod") == "pass" and entry_rl:
        rl, rl_tail = runtime_load(node, proj, entry_rl)
        print(f"== runtime load ({entry_rl}): {rl}", flush=True)
        # Bounded repair on a require-time crash — the only evidence for the
        # class static checks can't see (an unexported member callers access,
        # a bad app.use() call). Model rewrites ONE file, named on line 1;
        # accepted only if the project still checks clean AND the load passes.
        for _rl_try in range(8):
            if rl == "serving" or calls >= args.max_calls:
                break
            ent_src = read(proj, entry_rl)
            blob = f"ENTRY FILE {entry_rl}:\n{ent_src[:4000]}\n\n"
            # Suspect derivation — the AT frame's file:line plus that line's
            # `identifier.member` dereference on a require-bound identifier
            # names the exact module + missing member. Without this the model
            # anchors to a file it already touched instead of the culprit.
            m_at = None
            for m_c in re.finditer(r"AT at Object\.<anonymous> \(([^()]+):(\d+):\d+\)", rl_tail):
                _c = os.path.relpath(m_c.group(1), proj).replace("\\", "/")
                if not _c.startswith("node_modules"):
                    m_at = m_c
                    break
            if m_at:
                try:
                    at_rel = os.path.relpath(m_at.group(1), proj).replace("\\", "/")
                    at_ln = int(m_at.group(2))
                    at_line = read(proj, at_rel).splitlines()[at_ln - 1]
                    hits = []
                    for ident, spec in re.findall(
                            r"(?:const|let|var)\s+([\w$]+)\s*=\s*require\(['\"](\.[^'\"]+)['\"]\)",
                            read(proj, at_rel)):
                        tgt = resolve_local(proj, at_rel, spec)
                        for mem in re.findall(rf"\b{re.escape(ident)}\.([\w$]+)", at_line):
                            hits.append(f"'{ident}.{mem}' resolves to member '{mem}' of {tgt}")
                    blob += (f"CRASH SITE {at_rel}:{at_ln}: `{at_line.strip()}`\n"
                             + "\n".join("  " + h for h in hits) + "\n")
                except Exception:
                    pass
            # Two-level require walk — the crashing module is often one step
            # below the entry (entry -> routes -> service/controller).
            seen, frontier = {entry_rl}, [entry_rl]
            for _lvl in range(2):
                nxt = []
                for f in frontier:
                    for m2 in re.finditer(r"require\(['\"](\.[^'\"]+)['\"]\)", read(proj, f)):
                        cand = resolve_local(proj, f, m2.group(1))
                        if cand and cand not in seen:
                            seen.add(cand)
                            nxt.append(cand)
                frontier = nxt
            for cand in sorted(seen - {entry_rl})[:8]:
                blob += f"REQUIRED MODULE {cand}:\n{read(proj, cand)[:4000]}\n\n"
            # Member-access contract — what callers dereference off each
            # required module (X.member / X['member']). The crashing file is
            # usually the one whose export surface contradicts this list.
            contract = {}
            for f in js_files(proj):
                fsrc = read(proj, f)
                for m2 in re.finditer(
                        r"(?:const|let|var)\s+([\w$]+)\s*=\s*require\(['\"](\.[^'\"]+)['\"]\)", fsrc):
                    ident, spec = m2.group(1), m2.group(2)
                    tgt = resolve_local(proj, f, spec)
                    if not tgt:
                        continue
                    members = set(re.findall(rf"\b{re.escape(ident)}\.([\w$]+)", fsrc))
                    if members:
                        contract.setdefault(tgt, set()).update(members)
            if contract:
                blob += "\nCALLER-DEREFERENCED MEMBERS (each module must actually export these):\n"
                for tgt, members in sorted(contract.items()):
                    blob += f"  {tgt}: {sorted(members)}\n"
            blob += "\nEXPORT SURFACES (what each required module actually exports now):\n"
            for cand in sorted(seen - {entry_rl})[:8]:
                en = export_names(read(proj, cand))
                desc = sorted(en) if isinstance(en, set) else ("opaque (module.exports = <expr>)" if en is None else "?")
                blob += f"  {cand}: {desc}\n"
            prompt = (f"A generated Node.js project's entry crashes at require-time.\n\n"
                      f"CRASH: {rl_tail[:300]}\n\n{blob[:18000]}"
                      f"RULES: identify the ONE file whose fix makes require succeed "
                      f"(exports the entry uses must exist; a bad call site may be "
                      f"corrected). Reply 'FILE: <path>' on the first line, then the "
                      f"complete corrected file content. No commentary.")
            nc = model_run(prompt, args, token)
            calls += 1
            mfile = re.match(r"FILE:\s*([^\s]+)\s*\n(.*)", nc, re.S)
            if not mfile or not os.path.isfile(os.path.join(proj, mfile.group(1))):
                rep["reverted"].append("runtime-load repair: unparseable/unknown file")
                break
            tf, orig = mfile.group(1), read(proj, mfile.group(1))
            write(proj, tf, clean(mfile.group(2)))
            e2, _ = check_project(node, npm, proj, ctx["phantoms"])
            rl2, rl_tail2 = runtime_load(node, proj, entry_rl)
            # Chain tolerance: load defects stack — a fix that makes the crash
            # MOVE (different message, or fail -> load_only/serving) fixed its
            # defect even though the load still isn't serving. An identical
            # crash or new check errors = no fix. 'serving' is the only finish.
            if e2 or (rl2 == "fail" and rl_tail2 == rl_tail):
                write(proj, tf, orig)
                rep["reverted"].append(f"runtime-load repair {tf}")
                print(f"   .. runtime-load repair {tf}: errs={len(e2)} load={rl2} — reverted", flush=True)
                continue
            rep["repaired"].append(f"{tf} (runtime-load repair)")
            print(f"   .. runtime-load repair {tf}: {'serving' if rl2 == 'serving' else 'progress ' + rl + '->' + rl2}", flush=True)
            rl, rl_tail, errs = rl2, rl_tail2, e2
        rep["runtime_load"] = rl
        rep["runtime_load_tail"] = rl_tail

    errs, warns = check_project(node, npm, proj, ctx["phantoms"])
    rep["final_errors"] = len(errs)
    rep["final_warnings"] = warns
    rep["final_error_list"] = errs
    rep["model_calls"] = calls

    mani_f, mani_state_f = load_manifest(proj)
    rep["manifest_valid"] = mani_state_f == "ok" and not any(
        "synthesized" in m for m in rep["mechanical"])
    rep["entry_point"] = entry_point(proj, mani_f) or "missing"
    rep["phantoms"] = sorted(ctx["phantoms"])

    open(os.path.join(HERE, "scaffold_repair", f"repair_report_node_{stamp}.json"), "w")\
        .write(json.dumps(rep, indent=2))
    print(json.dumps({k: rep[k] for k in ["initial_errors", "final_errors", "model_calls",
                                          "mechanical", "repaired", "reverted", "entry_point"]},
                     indent=2, default=str), flush=True)


if __name__ == "__main__":
    main()
