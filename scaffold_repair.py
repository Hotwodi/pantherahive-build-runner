#!/usr/bin/env python3
"""
Analyzer-feedback repair loop for generated Flutter scaffolds.

  python scaffold_repair.py --dir scaffold_bench/98cfe2fe-... \
      --model @cf/meta/llama-3.3-70b-instruct-fp8-fast

Loop (bounded):
  flutter analyze -> errors grouped by file -> repair each file in
  dependency order (models -> services -> ui -> tests -> main) via a
  targeted model call -> re-analyze per file; a repair that increases the
  total error count is reverted. Repeats until 0 errors or budget out.

Safeguards (per design): cascade-aware ordering, dependency-aware prompts
(sibling digests + keep-API-stable rule), per-file regression revert,
bounded passes/model calls. Gates on analyzer ERRORS only — warnings are
reported but never block.

Works on a COPY under scaffold_repair/ so the source artifact is preserved.
Model calls go through /api/make/model/run (internal accounts may pass
model + maxTokens). Writes repair_report.json + prints the pass table.
"""

import argparse, json, os, re, shutil, subprocess, sys, time, urllib.request, urllib.error

BASE = "https://pantherahive.com"
HERE = os.path.dirname(os.path.abspath(__file__))
MODEL = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"


def req(method, path, body=None, token=None):
    h = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
    if token: h["Authorization"] = "Bearer " + token
    try:
        r = urllib.request.urlopen(urllib.request.Request(
            BASE + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers=h), timeout=180)
        return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try: return e.code, json.loads(e.read() or b"{}")
        except Exception: return e.code, {}


def sh(cmd, cwd, timeout=600):
    # Orphan-proof timeout: shell=True spawns cmd.exe whose children (npm etc.)
    # outlive a direct kill and hold our output pipes open, hanging
    # communicate() forever. Kill the whole tree via taskkill on timeout.
    if sys.platform == "win32":
        p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, shell=True,
                             creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            subprocess.run(f'taskkill /F /T /PID {p.pid}', capture_output=True,
                           shell=True)
            try:
                out, err = p.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                out, err = "", ""
            return 124, (out or "") + (err or "") + f"\n[timeout {timeout}s — tree killed]"
        return p.returncode, (out or "") + (err or "")
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                       timeout=timeout, shell=False)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def which(x):
    for p in os.environ.get("PATH", "").split(os.pathsep):
        for cand in (x + ".bat", x, x + ".cmd"):
            fp = os.path.join(p, cand)
            if os.path.isfile(fp):
                return fp
    return None


DIAG_RE = re.compile(
    r"^\s*(error|warning|info|lint)\s+-\s+(.*?)\s+-\s+(.+?):(\d+):(\d+)\s+-\s+(\S+)\s*$")

# sdk:-sourced dev deps can't be resolved by `pub add` (no pub.dev version) —
# inject the YAML block directly. pub.dev-hosted dev deps use pub add --dev.
SDK_DEV_DEPS = {"flutter_test": "  flutter_test:\n    sdk: flutter\n"}
PUB_DEV_DEPS = {"test"}


def analyze(fl, proj):
    """Return (errors:[{file,line,code,msg}], warnings:int) via flutter analyze.

    A dependency-resolution failure produces NO diagnostic lines — count it
    as a pubspec.yaml error so a broken manifest can never read as 'clean'.
    """
    rc, out = sh(f'"{fl}" analyze', proj, 600)
    errs, warns = [], 0
    for line in out.splitlines():
        mm = DIAG_RE.match(line)
        if not mm: continue
        sev, msg, path, ln, _col, code = mm.groups()
        p = path.replace("/", os.sep)
        p = os.path.relpath(p, proj) if os.path.isabs(p) else p
        if sev == "error":
            errs.append({"file": p.replace(os.sep, "/"), "line": int(ln),
                         "code": code, "msg": msg})
        else:
            warns += 1
    if not errs and re.search(r"version solving failed|Failed to update packages|Could not resolve|pubspec\.yaml.*error", out, re.I):
        tail = " | ".join(l.strip() for l in out.splitlines() if "Because" in l or "doesn't match" in l or "solving failed" in l)
        errs.append({"file": "pubspec.yaml", "line": 1, "code": "pub_resolution_failed",
                     "msg": tail[:300] or out.strip()[-300:]})
    if not errs and rc != 0:
        # Tool CRASH produced no parseable diagnostics (e.g. malformed pubspec
        # kills FlutterManifest.createFromString) — silence must never read as
        # 'clean'. But `flutter analyze` also exits 1 when only warnings/infos
        # exist: parsed diagnostic lines (warns>0) prove the tool RAN — a crash
        # leaves zero output or a stack signature. Measured: the old rule
        # reported a phantom pubspec.yaml error on every warning-bearing clean
        # project and blocked builds on converged artifacts.
        crash_sig = re.search(r"Unhandled exception|createFromString|Dart analysis|stack trace|_TypeError|NoSuchMethod|RangeError|Failed to", out)
        if warns == 0 or crash_sig:
            head = " | ".join(l.strip() for l in out.splitlines() if l.strip())[:280]
            errs.append({"file": "pubspec.yaml", "line": 1, "code": "tool_crashed",
                         "msg": head or f"flutter analyze exited rc={rc}"})
    return errs, warns


PUBSPEC_OK_KEYS = {"name", "description", "version", "environment", "dependencies",
                   "dev_dependencies", "dependency_overrides", "flutter", "flutter_lints",
                   "publish_to", "homepage", "repository", "issue_tracker", "documentation",
                   "platforms", "screenshots", "funding", "topics", "false_secrets",
                   "advisories", "resolution", "workspace", "executables", "msix_config"}


def sanitize_pubspec(proj):
    """Rewrite a malformed pubspec.yaml into canonical minimal form.

    Generated manifests emit nested/duplicate sections, package-URI dep keys
    ('package:path/path.dart'), and bogus top-level keys (files:/test:/
    analyzes:) that CRASH FlutterManifest.createFromString — the tool dies
    rc=255 before analyze/pub/build can read the project. Rebuild from the
    recoverable parts (name, env sdk constraint); real deps get re-declared
    mechanically by the pub-add repair path. Returns True when rewritten."""
    psp = os.path.join(proj, "pubspec.yaml")
    if not os.path.isfile(psp):
        return False
    txt = open(psp, encoding="utf-8").read()
    try:
        import yaml
        d = yaml.safe_load(txt)
        tops = re.findall(r"^(\w[\w_]*):", txt, re.M)
        if isinstance(d, dict) and set(d) <= PUBSPEC_OK_KEYS \
           and len(tops) == len(set(tops)):
            return False  # already clean — never rewrite a valid pubspec
    except Exception:
        pass
    name_m = re.search(r"^name:\s*([A-Za-z_][\w]*)\s*$", txt, re.M)
    name = name_m.group(1) if name_m else "generated_app"
    env_m = re.search(r"^environment:\s*\n\s*sdk:\s*['\"]?([^'\"\n]+)", txt, re.M)
    envc = env_m.group(1).strip() if env_m else "^3.9.0"
    if not re.match(r"^[><=^~\d.!\s]+$", envc):
        envc = "^3.9.0"
    body = (f"name: {name}\n"
            "description: Generated application scaffold.\n"
            "publish_to: 'none'\n"
            "version: 1.0.0+1\n\n"
            "environment:\n"
            f"  sdk: '{envc}'\n\n"
            "dependencies:\n"
            "  flutter:\n"
            "    sdk: flutter\n\n"
            "dev_dependencies:\n"
            "  flutter_test:\n"
            "    sdk: flutter\n\n"
            "flutter:\n"
            "  uses-material-design: true\n")
    open(psp, "w", encoding="utf-8").write(body)
    return True


# dependency ordering: callee files repair before their callers
TIERS = [
    ("pubspec.yaml", 0),
    ("models/", 1), ("model/", 1), ("entities/", 1), ("domain/", 1),
    ("data/", 2), ("repositories/", 2), ("repository/", 2),
    ("services/", 3), ("service/", 3), ("providers/", 3), ("state/", 3),
    ("ui/", 4), ("features/", 4), ("screens/", 4), ("widgets/", 4), ("pages/", 4),
    ("main.dart", 5),
    ("test/", 6),
]

def tier(path):
    p = path.replace("\\", "/")
    for pref, t in TIERS:
        if pref in p:
            return t
    return 4


def extract_types(files):
    """Dependency graph: {ClassName: {file, ctor_params:[(name,type,named)]}}.
    Parses generated-code shapes: 'final Type _f;' fields + 'ClassName(this._f,
    {required this.x, T y})' constructors. Crude regexes are fine here —
    artifacts are small and model-written."""
    types = {}
    for f, c in files.items():
        if not f.endswith(".dart"): continue
        # fieldname -> declared type (findall yields (type, name) tuples)
        fields = {n: t for t, n in re.findall(
            r"(?:final|late|var|static)?\s*([A-Z]\w*(?:<[^>]*>)?)\??\s+(_?\w+)\s*[=;]", c)}
        for cm in re.finditer(r"class\s+(\w+)", c):
            cls = cm.group(1)
            params = []
            ct = re.search(re.escape(cls) + r"\s*\(([^)]*)\)", c)
            if ct:
                for prm in ct.group(1).split(","):
                    prm = prm.strip()
                    if not prm: continue
                    named = prm.startswith("{") or "required" in prm
                    prm = prm.strip("{}").replace("required", "").strip().rstrip("?")
                    mm = re.match(r"(?:this\.(\w+)|([\w<>\?]+)\s+(\w+))", prm)
                    if not mm: continue
                    if mm.group(1):
                        fname = mm.group(1)
                        params.append((fname.lstrip("_"), fields.get(fname) or fields.get("_" + fname), named))
                    else:
                        params.append((mm.group(3), mm.group(2).rstrip("?"), named))
            types[cls] = {"file": f, "params": [p for p in params if p[1]]}
    return types


def locator_closure(root_types, types):
    """Transitive ctor deps for root_types → topo-ordered constructible list.
    Unconstructible params (non-class types, cycles) mark the chain uncovered."""
    order, seen, uncovered = [], set(), set()
    def visit(t, stack):
        if t in seen: return
        if t in stack or t not in types:
            uncovered.add(t); return
        stack.add(t)
        for _n, pt, _nd in types[t]["params"]:
            visit(pt, stack)
        stack.discard(t)
        if t not in uncovered and all(pt not in uncovered for _n, pt, _nd in types[t]["params"]):
            seen.add(t); order.append(t)
        else:
            uncovered.add(t)
    for r in root_types:
        visit(r, set())
    return order, uncovered


def emit_locator(order, types, pkg, prev_loc=None):
    """Mechanical composition root — static fields in dependency order.

    Monotonic: `static final` lines the previous locator already proved are
    kept VERBATIM — a type whose constructor closure went uncovered this pass
    must not silently disappear (measured: PackingTemplateScreen dropped at
    pass 3 -> new undefined_getter on main.dart). New types append only."""
    kept, have = [], set()
    if prev_loc:
        for m in re.finditer(r"static final (\w+) (\w+) = (.*?);", prev_loc):
            kept.append(f"  static final {m.group(1)} {m.group(2)} = {m.group(3)};")
            have.add(m.group(1))
    lines = [f"// Composition root — single owner of the dependency graph.",
             f"class ServiceLocator {{\n  ServiceLocator._();"]
    lines += kept
    for t in order:
        if t in have: continue
        nm = t[0].lower() + t[1:]
        args = ", ".join((f"{n}: {pt[0].lower() + pt[1:]}" if nd else pt[0].lower() + pt[1:])
                         for n, pt, nd in types[t]["params"])
        lines.append(f"  static final {t} {nm} = {t}({args});")
        have.add(t)
    lines.append("}")
    prev_imps = set(re.findall(r"import '([^']+)';", prev_loc or ""))
    new_imps = {f"package:{pkg}/{re.sub(r'^lib/', '', types[t]['file'])}"
                for t in have if t in types}
    imps = sorted(prev_imps | new_imps)
    body = "\n".join(f"import '{i}';" for i in imps) + "\n\n" + "\n".join(lines) + "\n"
    lm = {m.group(1): m.group(2) for m in re.finditer(r"static final (\w+) (\w+) =", "\n".join(kept))}
    lm.update({t: t[0].lower() + t[1:] for t in order if t in types})
    return body, lm


def digest_file(path, content):
    """Same compact-signature digest the worker feeds sibling prompts."""
    keep = []
    for l in content.splitlines():
        s = l.strip()
        if s.startswith(("import ", "from ")) or \
           re.match(r"^(class|abstract class|enum|mixin|extension|typedef)\s", s) or \
           re.match(r"^(const|factory)\b", s) or \
           re.match(r"^[A-Z]\w*\s*\(.*(?:this\.|required)", s) or \
           re.search(r"\bget\s+\w+\s*=>", s) or \
           re.match(r"^(static\s+)?[\w<>?,\s\*]+\s+get\s+\w+", s) or \
           (re.match(r"^(static\s+)?(async\s+)?(Future|Stream|void|int|String|bool|double|num|List|Map|Set|[A-Z][\w]*)[\w<>?,\s\*]*\s+\w+\s*\(", s)
            and not s.startswith("return ")):
            keep.append(s)
    return f"{path} — " + " | ".join(keep)[:500]


def clean(raw):
    t = str(raw or "").strip()
    m = re.match(r"^```[\w+-]*\n([\s\S]*?)\n?```\s*$", t)
    if m: t = m.group(1)
    t = re.sub(r"^`{1,4}[\w+-]*[^\S\n]*", "", t)
    t = re.sub(r"\n?`{3,4}\s*$", "", t)
    t = re.sub(r"^\s*(part\s+of|library)\s+[^;]+;[ \t]*$", "", t, flags=re.M)
    return t.strip()


def pub_cache_dir():
    """Pub's package cache — honors PUB_CACHE, falls back per-platform."""
    env = os.environ.get("PUB_CACHE")
    if env:
        return os.path.join(env, "hosted", "pub.dev") if not env.endswith("pub.dev") else env
    if sys.platform == "win32":
        return os.path.join(os.environ.get("LOCALAPPDATA", ""), "Pub", "Cache", "hosted", "pub.dev")
    return os.path.expanduser("~/.pub-cache/hosted/pub.dev")


def resolved_versions(proj):
    """{package: version} from pubspec.lock — the ACTUAL resolved API surface."""
    lock = os.path.join(proj, "pubspec.lock")
    vers = {}
    if not os.path.isfile(lock):
        return vers
    cur = None
    for l in open(lock, encoding="utf-8", errors="replace"):
        m = re.match(r"^  (\S+):\s*$", l)
        if m:
            cur = m.group(1)
            continue
        v = re.match(r'^\s+version:\s*"([^"]+)"', l)
        if v and cur:
            vers[cur] = v.group(1)
            cur = None
    return vers


_SIG = re.compile(
    r"^\s*(static\s+)?(const\s+|factory\s+|Future|Stream|void|int|double|num|bool|String|List|Map|Set|[A-Z]\w*|get\b)"
)


def pkg_api_hint(pkg_name, type_name, vers):
    """Extract the real declaration of `type_name` (or a top-level function)
    from the RESOLVED package in .pub-cache — the model must repair against the
    installed API, not its memory of another version. Returns ~60 signature
    lines or None."""
    ver = vers.get(pkg_name)
    if not ver:
        return None
    root = os.path.join(pub_cache_dir(), f"{pkg_name}-{ver}", "lib")
    if not os.path.isdir(root):
        return None
    needle = re.compile(r"(?:class|enum|mixin|extension|abstract\s+class|abstract\s+final\s+class)\s+" + re.escape(type_name) + r"\b")
    top_fn = re.compile(r"^\s*(?:static\s+)?[\w<>?,\s\*]+\s+" + re.escape(type_name) + r"\s*\(")
    hit_file, hit_line = None, None
    for dirpath, _d, fs in os.walk(root):
        for f in fs:
            if not f.endswith(".dart"):
                continue
            fp = os.path.join(dirpath, f)
            try:
                lines = open(fp, encoding="utf-8", errors="replace").read().splitlines()
            except OSError:
                continue
            for i, l in enumerate(lines):
                if needle.search(l) or top_fn.search(l):
                    hit_file, hit_line = fp, i
                    break
            if hit_file:
                break
        if hit_file:
            break
    if not hit_file:
        return None
    lines = open(hit_file, encoding="utf-8", errors="replace").read().splitlines()
    out, depth, started = [], 0, False
    for l in lines[hit_line:hit_line + 200]:
        out.append(l.rstrip())
        depth += l.count("{") - l.count("}")
        if "{" in l:
            started = True
        if started and depth <= 0:
            break
        if len(out) >= 60:
            out.append("    // … (truncated)")
            break
    return f"package:{pkg_name} {ver} — {os.path.relpath(hit_file, root).replace(os.sep, '/')}:\n" + "\n".join(out)


def api_hints_for(errs, files, vers):
    """For each error file, gather the RESOLVED-API blocks of package types its
    diagnostics touch (API-version drift — measured: FilePicker.platform vs v11
    statics, sqlite3.openDatabase sqflite-API confusion)."""
    hints, seen = [], set()
    for e in errs:
        src = files.get(e["file"], "")
        pkgs = re.findall(r"import\s+'package:(\w+)/", src)
        tname = None
        tm = re.search(r"for the type '(\w+)'", e["msg"]) or \
             re.search(r"(?:class|name|function|method|getter|setter|constructor) '(\w+)'", e["msg"]) or \
             re.search(r"The (?:method|getter|function) '(\w+)'", e["msg"])
        if tm:
            tname = tm.group(1)
        for pk in pkgs:
            if pk not in vers:
                continue
            # member diagnostics: resolve the receiver TYPE inside the pkg;
            # bare 'undefined function X' on a prefixed call: resolve X itself
            for probe in ({tname, *[m for m in re.findall(r"\'(\w+)\'", e["msg"]) if m != tname]} - {None}):
                key = (pk, probe)
                if key in seen:
                    continue
                h = pkg_api_hint(pk, probe, vers)
                if h:
                    hints.append(h)
                    seen.add(key)
                    break
    return "\n\n".join(hints[:4])[:6000]


_PUBDEV_CACHE = {}

def pubdev_exists(name):
    """Does this package exist on pub.dev? The hard rule for dep coherence:
    NO dependency may be introduced or kept unless its existence is verified —
    invented packages are the ReportRelay failure class (email_delivery,
    report_def, report_def_editor were generated as deps AND as local files)."""
    if name in _PUBDEV_CACHE:
        return _PUBDEV_CACHE[name]
    for attempt in range(2):
        try:
            r = urllib.request.urlopen(urllib.request.Request(
                f"https://pub.dev/api/packages/{name}",
                headers={"User-Agent": "Mozilla/5.0"}), timeout=20)
            _PUBDEV_CACHE[name] = (r.status == 200)
            break
        except urllib.error.HTTPError as e:
            _PUBDEV_CACHE[name] = (e.code != 404)
            break
        except Exception:
            if attempt == 1:
                _PUBDEV_CACHE[name] = True  # 2x network fail — don't condemn
            else:
                time.sleep(1)
    return _PUBDEV_CACHE[name]


def phantom_deps(proj):
    """Declared pubspec dependencies that do NOT exist on pub.dev.
    sdk:-sourced entries (flutter, flutter_test) are skipped — no pub.dev page."""
    psp = os.path.join(proj, "pubspec.yaml")
    if not os.path.isfile(psp):
        return []
    txt = open(psp, encoding="utf-8", errors="replace").read()
    phantoms = []
    lines = txt.splitlines()
    in_deps = False
    i = 0
    while i < len(lines):
        l = lines[i]
        i += 1
        if re.match(r"^(dev_)?dependencies:\s*$", l):
            in_deps = True
            continue
        if in_deps and re.match(r"^\S", l):
            in_deps = False
            continue
        if not in_deps:
            continue
        m = re.match(r"^(\s+)(\w+):\s*(.*)$", l)
        if not m:
            continue
        indent, name, val = len(m.group(1)), m.group(2), m.group(3).strip()
        if not val:
            # map-style dep (`name:` then subkeys) — sdk-sourced iff its OWN
            # continuation lines carry `sdk:`; a single-line value dep is hosted
            j = i
            sdk_sourced = False
            while j < len(lines):
                nl = lines[j]
                if not nl.strip():
                    j += 1
                    continue
                ni = len(nl) - len(nl.lstrip())
                if ni <= indent:
                    break
                if re.match(r"^\s*sdk:", nl):
                    sdk_sourced = True
                    break
                j += 1
            if sdk_sourced:
                continue
        if not pubdev_exists(name):
            phantoms.append(name)
    return phantoms


def dart_files(proj):
    out = []
    for root, _d, fs in os.walk(proj):
        for f in fs:
            if f.endswith((".dart", ".yaml")) and "_raw.md" not in f and \
               not root.startswith(os.path.join(proj, "build")) and \
               ".dart_tool" not in root and "windows" not in root and \
               "ephemeral" not in root:
                out.append(os.path.relpath(os.path.join(root, f), proj).replace(os.sep, "/"))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True, help="extracted scaffold project dir")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--max-passes", type=int, default=3)
    ap.add_argument("--max-calls", type=int, default=30, help="total model calls")
    ap.add_argument("--build", action="store_true", help="attempt flutter build at 0 errors")
    ap.add_argument("--contracts", default="", help="JSON {path: provides} contract registry from generation")
    args = ap.parse_args()

    src = os.path.abspath(args.dir)
    stamp = time.strftime("%H%M%S")
    proj = os.path.join(HERE, "scaffold_repair", os.path.basename(src) + "_" + stamp)
    shutil.copytree(src, proj, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("build", ".dart_tool", "windows", "_raw.md"))
    print(f"== workdir {proj}", flush=True)

    s, d = req("POST", "/api/auth/login",
               {"email": os.environ.get("RG_EMAIL", "rgf51795220210@pantherahive.test"),
                "password": os.environ.get("RG_PASSWORD", "Gate1234!")})
    token = d.get("token")
    if not token: print("login failed:", s, d); sys.exit(1)

    fl = which("flutter")
    if not fl: print("flutter not on PATH"); sys.exit(1)

    try:
        import yaml
        pkg = yaml.safe_load(open(os.path.join(proj, "pubspec.yaml"), encoding="utf-8").read()).get("name", "app")
    except Exception:
        pkg = "app"

    rep = {"source": src, "workdir": proj, "model": args.model,
           "passes": [], "model_calls": 0, "reverted": [], "repaired": []}
    # Contract registry — generation's authoritative cross-file API surface.
    # Arbitrates caller-vs-callee disputes: a param the contract never
    # declared is a CALLER violation (strip it), one it did declare is a
    # CALLEE gap (grow the member). Absent registry → old heuristic path.
    cparams = {}
    cmembers = {}  # class -> declared method/member names (registry)
    cj = {}
    if args.contracts:
        try:
            cj = json.load(open(args.contracts, encoding="utf-8"))
            for _cp, spec in cj.items():
                cm0 = re.search(r"class\s+(\w+)", str(spec))
                if cm0:
                    members = set(re.findall(r"(?:[\w<>,?\[\]]+\s+)+(\w+)\s*\([^;{]*\)\s*;", str(spec)))
                    members -= {cm0.group(1)}
                    cmembers.setdefault(cm0.group(1), set()).update(members)
                for ctor in re.finditer(r"\b([A-Za-z_]\w*)\s*\(([^()]*)\)", str(spec)):
                    tname, plist = ctor.group(1), ctor.group(2)
                    names = set(re.findall(r"this\.(\w+)", plist))
                    for part in plist.split(","):
                        part = part.strip().rstrip("}])")
                        mm = re.search(r"(\w+)\s*$", part)
                        if mm and mm.group(1) not in ("required", "final", "late", "const", "void", "this", tname):
                            names.add(mm.group(1))
                    cparams.setdefault(tname, set()).update(names)
            rep["contracts_loaded"] = len(cj)
        except Exception as _ce:
            rep["contracts_error"] = str(_ce)
    if sanitize_pubspec(proj):
        rep.setdefault("mechanical", []).append("pubspec.yaml sanitized (malformed manifest -> canonical minimal)")
        print("   .. pubspec.yaml: malformed manifest sanitized to canonical form", flush=True)
        try:
            import yaml as _y2
            pkg = _y2.safe_load(open(os.path.join(proj, "pubspec.yaml"), encoding="utf-8").read()).get("name", "app")
        except Exception:
            pass
    sh(f'"{fl}" pub get', proj, 600)
    calls = 0
    solo_fails = {}   # per-file reverted solo repairs — cap stops re-burning

    for p in range(1, args.max_passes + 1):
        errs, warns = analyze(fl, proj)
        print(f"== pass {p}: {len(errs)} errors, {warns} warnings", flush=True)
        rep["passes"].append({"pass": p, "phase": "start", "errors": len(errs), "warnings": warns})
        if not errs:
            break
        by_file = {}
        for e in errs:
            by_file.setdefault(e["file"], []).append(e)
        files = {f: open(os.path.join(proj, f), encoding="utf-8").read()
                 for f in dart_files(proj) if os.path.isfile(os.path.join(proj, f))}
        # Dep coherence (hard rule): declared deps that don't exist on pub.dev
        # are phantoms — never `pub add` them; strip them and route their
        # package: imports to local files/reimplementation instead.
        phantoms = phantom_deps(proj)
        if phantoms:
            print(f"   .. phantom deps detected (not on pub.dev): {phantoms}", flush=True)

        # Map errors to OWNING files: a caller's 'undefined X on type T' is
        # often the callee's job — find the file declaring 'class T' (or X)
        # and hand it a derived diagnostic so the callee gains the member.
        # package: URI misses route to pubspec.yaml (declare the dependency).
        derived = {}
        synth_targets = []
        caller_strips = {}  # contract-forbidden args to strip from callers
        decl = {}
        for f, c in files.items():
            for mm in re.finditer(r"^(?:abstract\s+)?(?:class|enum|mixin)\s+(\w+)", c, re.M):
                decl[mm.group(1)] = f
        for e in errs:
            m = re.search(r"(?:Undefined (?:class|name|method|getter|setter|function|constructor)|(?:method|getter|setter|function|constructor) '(\w+)' isn't defined for the type) '?(\w+)?", e["msg"])
            tname = None
            tm = re.search(r"for the type '(\w+)'", e["msg"])
            um = re.search(r"Undefined (?:class|name) '(\w+)'", e["msg"])
            if tm: tname = tm.group(1)
            elif um: tname = um.group(1)
            if tname and tname in decl and decl[tname] != e["file"]:
                sym = (m.group(1) if m and m.group(1) else None) or tname
                derived.setdefault(decl[tname], []).append(
                    f"callers require '{sym}' on type '{tname}' (used at {e['file']}:{e['line']}) — add the missing member or compatible API")
            # undefined_named_parameter names a PARAM, not a type — resolve
            # the callee by the constructor call on the caller's error line
            # and route the fix to the CALLEE: it must grow the parameter the
            # caller already passes. (Caller-side repairs deadlock — dropping
            # the arg loses the feature; pair-repair can't find the mate
            # because no type name appears in the diagnostic.)
            if e["code"] == "undefined_named_parameter":
                pm2 = re.search(r"parameter '(\w+)'", e["msg"])
                sl = files.get(e["file"], "").splitlines()
                i2 = e["line"] - 1
                if pm2 and 0 <= i2 < len(sl):
                    # The diagnostic points at the ARGUMENT line — the callee
                    # constructor is the innermost Type( whose paren encloses
                    # it. Walk backward; a line with net-open parens holds the
                    # enclosing call. (Multi-line calls: `PhotoNote(\n args…)`.)
                    depth, callee2 = 0, None
                    for j in range(i2, max(-1, i2 - 8), -1):
                        depth += sl[j].count(")") - sl[j].count("(")
                        if depth < 0:
                            for cm3 in re.finditer(r"\b([A-Z]\w*)\s*\(", sl[j]):
                                if cm3.group(1) in decl:
                                    callee2 = cm3.group(1)
                            if callee2: break
                    # Contract arbitration: the registry declares the callee's
                    # parameters. An undeclared param is a CALLER violation —
                    # strip it deterministically below instead of growing the
                    # callee to bless contract drift.
                    if callee2 and callee2 in cparams and pm2.group(1) not in cparams[callee2]:
                        caller_strips.setdefault(e["file"], []).append((i2, pm2.group(1), callee2))
                    elif callee2 and decl[callee2] != e["file"]:
                        derived.setdefault(decl[callee2], []).append(
                            f"callers pass named parameter '{pm2.group(1)}' to '{callee2}()' "
                            f"(at {e['file']}:{e['line']}) — add a matching named constructor "
                            f"parameter (e.g. 'this.{pm2.group(1)}' with a suitable type/optional)")
            # missing_required_argument arbitration: the caller omitted a
            # param. If the registry never declared it on the callee, the
            # CALLEE drifted (added an undeclared requirement) — route the
            # fix to the callee to relax it. Declared params stay caller-side
            # (locator-arg injection / model repair handles supply).
            if e["code"] == "missing_required_argument" and cparams:
                pm3 = re.search(r"parameter '(\w+)'", e["msg"])
                sl3 = files.get(e["file"], "").splitlines()
                i3 = e["line"] - 1
                if pm3 and 0 <= i3 < len(sl3):
                    depth3, callee3 = 0, None
                    for j in range(i3, max(-1, i3 - 8), -1):
                        depth3 += sl3[j].count(")") - sl3[j].count("(")
                        if depth3 < 0:
                            for cm4 in re.finditer(r"\b([A-Z]\w*)\s*\(", sl3[j]):
                                if cm4.group(1) in decl:
                                    callee3 = cm4.group(1)
                            if callee3: break
                    if (callee3 and callee3 in cparams and pm3.group(1) not in cparams[callee3]
                            and decl[callee3] != e["file"]):
                        derived.setdefault(decl[callee3], []).append(
                            f"parameter '{pm3.group(1)}' of '{callee3}()' is required at callers but NOT in your "
                            f"declared contract — make it optional or give it a default so the signature "
                            f"matches the registry (callers will not supply it)")
            # Type referenced but declared NOWHERE — genuinely missing
            # functionality, not drift. In a model file the fix is to declare
            # the class where it's used (TripItem case); elsewhere it stays a
            # caller-side repair. Evidence required: the analyzer must confirm
            # improvement or the change reverts like any other.
            ut = re.search(r"Undefined (?:class|name) '(\w+)'|The name '(\w+)' isn't a type", e["msg"])
            utn = (ut.group(1) or ut.group(2)) if ut else None
            if utn and utn not in decl and e["code"] in (
                    "undefined_class", "undefined_identifier", "non_type_as_type_argument",
                    "undefined_method") and tier(e["file"]) <= 1:
                derived.setdefault(e["file"], []).append(
                    f"type '{utn}' is referenced but declared nowhere in the project — "
                    f"DECLARE it in this file matching how call sites use it")
            um2 = re.search(r"'package:(\w+)/([^']*)'", e["msg"])
            if e["code"] in ("uri_does_not_exist", "uri_doesnt_exist") and um2:
                pkn, relp = um2.group(1), um2.group(2)
                if pkn == pkg:
                    # same-package URI miss = a file the generator REFERENCED
                    # but never wrote — synthesized below (bounded), and kept
                    # only if the analyzer confirms it satisfies the callers.
                    if relp.endswith(".dart"):
                        synth_targets.append("lib/" + relp)
                elif pkn in SDK_DEV_DEPS or pkn in PUB_DEV_DEPS:
                    derived.setdefault("pubspec.yaml", []).append(
                        f"dev import '{pkn}' undeclared — declare it under dev_dependencies" +
                        (" (sdk: flutter)" if pkn in SDK_DEV_DEPS else ""))
                elif pkn in phantoms:
                    # Invented package — pub add can't fix this. The per-file
                    # phantom block rewrites the import to a local file or
                    # strips it; the file then reimplements the types it used.
                    derived.setdefault(e["file"], []).append(
                        f"'package:{pkn}' does NOT exist on pub.dev — it was invented. Remove the "
                        f"import and implement the referenced types locally (or import the "
                        f"project's own file if one provides them)")
                elif pkn not in ("flutter", pkg) and pubdev_exists(pkn):
                    derived.setdefault("pubspec.yaml", []).append(
                        f"dependency '{pkn}' is imported but not declared — add it to dependencies with a real pub.dev version")
                elif pkn not in ("flutter", pkg):
                    # undeclared AND nonexistent — same local-reimplementation path
                    derived.setdefault(e["file"], []).append(
                        f"'package:{pkn}' does NOT exist on pub.dev — it was invented. Remove the "
                        f"import and implement the referenced types locally")
        targets = sorted(set(by_file) | set(derived),
                         key=lambda f: (tier(f), -(len(by_file.get(f, [])) + len(derived.get(f, [])))))
        missing_pkgs = sorted(set(re.findall(r"dependency '(\w+)'", "\n".join(d for dl in derived.values() for d in dl))))
        sdk_dev = [pk for pk in SDK_DEV_DEPS
                   if any(f"'{pk}'" in d for dl in derived.values() for d in dl)]
        pub_dev = [pk for pk in PUB_DEV_DEPS
                   if any(f"'{pk}'" in d for dl in derived.values() for d in dl)]

        # Composition root: constructor-arg errors mean callers are asked to
        # fabricate a dependency graph — trace ctor param types transitively
        # and synthesize ONE ServiceLocator owning the chain (measured: UI
        # deadlocks were TaskRepository(StorageService, SyncService) called
        # with 0 args — unfixable per-file, fixable as architecture).
        types = extract_types(files)
        locator_map, locator_path = {}, "lib/services/service_locator.dart"
        ctor_roots = set()
        CTOR_CODES = ("not_enough_positional_arguments", "missing_required_argument",
                      "extra_positional_arguments_could_be_named", "undefined_function")
        for e in errs:
            if e["code"] not in CTOR_CODES: continue
            mm = re.search(r"expected by '(\w+)\.new'|'(\w+)' isn't defined", e["msg"])
            tname = mm.group(1) or mm.group(2) if mm else None
            if not tname and e["file"] in files:
                src = files[e["file"]].splitlines()
                if e["line"] <= len(src):
                    cm = re.search(r"\b([A-Z]\w*)\s*\(", src[e["line"] - 1])
                    tname = cm.group(1) if cm else None
            if tname and tname in types:
                ctor_roots.add(tname)
        # Monotonic coverage: never shrink an existing locator — callers that
        # already adopted ServiceLocator.x must not lose their provider. Seed
        # roots from the current locator's 'static final Type name' entries.
        if locator_path in files:
            ctor_roots |= set(re.findall(r"static final (\w+) \w+ =", files[locator_path]))
        if ctor_roots:
            order, uncovered = locator_closure(ctor_roots, types)
            if order or locator_path in files:
                prev_loc = files.get(locator_path)
                body, locator_map = emit_locator(order, types, pkg, prev_loc)
                os.makedirs(os.path.dirname(os.path.join(proj, locator_path)), exist_ok=True)
                open(os.path.join(proj, locator_path), "w", encoding="utf-8").write(body)
                files[locator_path] = body
                e2, _ = analyze(fl, proj)
                if len(e2) > len(errs):
                    if prev_loc is None:
                        os.remove(os.path.join(proj, locator_path))
                        files.pop(locator_path, None)
                    else:
                        open(os.path.join(proj, locator_path), "w", encoding="utf-8").write(prev_loc)
                        files[locator_path] = prev_loc
                    locator_map = {}
                    rep.setdefault("locator_debug", []).append(body)
                    print(f"   .. {locator_path}: synthesized but introduced errors ({len(errs)}->{len(e2)}) — reverted", flush=True)
                else:
                    rep["repaired"].append(f"{locator_path} (composition root: {', '.join(locator_map.values())})")
                    print(f"   .. {locator_path}: synthesized ({', '.join(order)}) -> total {len(errs)}->{len(e2)}", flush=True)
                    errs = e2
            if uncovered:
                rep.setdefault("locator_uncovered", []).extend(sorted(uncovered))

        # Missing-file synthesis — bounded (≤2/pass), reference-checked: the
        # model writes a file callers already import, implementing ONLY the
        # contract the usage sites imply. The analyzer is the evidence gate:
        # no improvement -> the file is deleted, never kept as a guess. This
        # is the fix for the "referenced but never generated" class
        # (PathProviderService: imported by 3 files, written by none).
        for relp in synth_targets[:2]:
            if calls >= args.max_calls or os.path.isfile(os.path.join(proj, relp)):
                continue
            imp = f"package:{pkg}/{relp[4:]}"
            usage = []
            for f2, c2 in files.items():
                if imp not in c2: continue
                for e in errs:
                    if e["file"] == f2:
                        usage.append(f"{f2}:{e['line']}: {e['msg']}")
                for l2 in c2.splitlines():
                    if re.search(r"\b[A-Z]\w*(?:Service|Provider|Repository|Helper|Manager|Client|Controller|Store|Dao|Data)\b", l2):
                        usage.append(f"{f2}: {l2.strip()[:120]}")
            digests = "\n".join(digest_file(f, c) for f, c in files.items())[:2000]
            prompt = (f"You are creating ONE missing file in a Flutter project — callers import "
                      f"'{imp}' but the file was never generated.\n\n"
                      f"CREATE FILE: {relp}\n\n"
                      f"HOW CALLERS USE IT (infer the contract from these sites):\n" +
                      "\n".join(usage[:45]) + "\n\n"
                      f"SIBLING DECLARATIONS:\n{digests}\n\n"
                      f"RULES: Implement ONLY the classes/members callers reference — infer the "
                      f"contract from usage sites. Output ONLY the complete file content, no fences "
                      f"or commentary. Null-safe Dart 3. Project imports as 'package:{pkg}/<path under lib/>'.")
            s, r = req("POST", "/api/make/model/run",
                       {"prompt": prompt, "model": args.model, "maxTokens": 4096}, token=token)
            calls += 1
            nc = clean(r.get("text", "") if s == 200 else "")
            if len(nc) < 40:
                continue
            os.makedirs(os.path.dirname(os.path.join(proj, relp)), exist_ok=True)
            open(os.path.join(proj, relp), "w", encoding="utf-8").write(nc)
            files[relp] = nc
            e2, _ = analyze(fl, proj)
            if len(e2) >= len(errs):
                os.remove(os.path.join(proj, relp))
                files.pop(relp, None)
                rep["reverted"].append(relp + " (synthesized)")
                print(f"   .. {relp}: synthesized but no improvement ({len(errs)}->{len(e2)}) — removed", flush=True)
            else:
                rep["repaired"].append(relp + " (synthesized missing file)")
                print(f"   .. {relp}: synthesized -> total {len(errs)}->{len(e2)}", flush=True)
                errs = e2
            rep["passes"].append({"pass": p, "file": relp + " (synth)", "errors_after": len(errs)})

        pass_reverted = []
        for target in targets:
            if calls >= args.max_calls:
                print("   !! model-call budget exhausted", flush=True); break
            # Diagnostics go stale as sibling repairs land — re-filter the
            # CURRENT error list; a file already fixed by a cascade is skipped.
            # Derived (callee-side) requirements never go stale on their own.
            cur = [e for e in errs if e["file"] == target]
            dlist = derived.get(target, [])
            if not cur and not dlist:
                print(f"   .. {target}: already clean via cascade — skipped", flush=True)
                continue
            diags = "\n".join(f"  line {e['line']}: {e['msg']} [{e['code']}]" for e in cur)
            if dlist:
                diags += "\n" + "\n".join("  REQUIRED BY CALLERS: " + d for d in dlist)

            # Mechanical fixes first: deterministic transforms beat burning
            # model calls. (a) undeclared deps -> `flutter pub add` resolves a
            # REAL published version (the model hallucinated ^3.7.0 for
            # pull_to_refresh, latest is 2.x — verified live). (b) a stray
            # 'const' on a non-const ctor — remove it at the diagnostic line.
            mech_fixed = False
            const_errs = [e for e in cur if e["code"] == "const_with_non_const"]
            if const_errs and os.path.isfile(os.path.join(proj, target)):
                lines = files.get(target, "").splitlines(keepends=True)
                orig = "".join(lines)
                hit = False
                for e in const_errs:
                    i = e["line"] - 1
                    if 0 <= i < len(lines) and "const " in lines[i]:
                        lines[i] = re.sub(r"\bconst\s+(?=[A-Z]\w*\s*\()", "", lines[i], count=1)
                        hit = True
                if not hit and "const " in orig:
                    # Diagnostic line drifted (scaffold templates vary across
                    # Flutter versions — measured: widget_test const-strip
                    # whiffed and the file fell through to reverting model
                    # repairs). `const` removal is always semantics-safe —
                    # a non-const call of a const ctor is legal — so a
                    # content-wide strip is sound; the analyzer gate decides.
                    newc = re.sub(r"\bconst\s+(?=[A-Z]\w*\s*\()", "", orig)
                    if newc != orig:
                        lines = newc.splitlines(keepends=True)
                        hit = True
                if hit:
                    newc = "".join(lines)
                    open(os.path.join(proj, target), "w", encoding="utf-8").write(newc)
                    files[target] = newc
                    e2, _ = analyze(fl, proj)
                    if len(e2) < len(errs):
                        rep["repaired"].append(target + " (const-strip)")
                        print(f"   .. {target}: const-strip -> total {len(errs)}->{len(e2)}", flush=True)
                        errs = e2; mech_fixed = True
                        rep["passes"].append({"pass": p, "file": target, "errors_after": len(errs)})
                    else:
                        open(os.path.join(proj, target), "w", encoding="utf-8").write(orig)
                        files[target] = orig
            # Missing void main() wrapper: generated test files sometimes emit
            # bare top-level setUp/group/test calls — a parse-error cascade
            # (measured: 6 errors in one adherence_test.dart). Wrapping the
            # post-import body in void main() converts parse errors into
            # actionable SEMANTIC errors — strictly better even at equal
            # count, so the keep-gate is no-parse-errors + count<=, not <.
            parse_codes = ("missing_identifier", "expected_token", "missing_function_body",
                           "expected_executable", "expected_string_literal")
            parse_errs = [e for e in cur if e["code"] in parse_codes]
            src_t = files.get(target, "")
            if (parse_errs and target.endswith(".dart") and "main(" not in src_t
                    and re.search(r"^\s*(setUp|setUpAll|tearDown|tearDownAll|group|test|testWidgets)\s*\(", src_t, re.M)):
                lines = src_t.splitlines(keepends=True)
                body_start = None
                for i, l in enumerate(lines):
                    s = l.strip()
                    if not s or s.startswith("//"):
                        continue
                    if re.match(r"^(import|export|part\s|library)\b", s):
                        continue
                    body_start = i
                    break
                if body_start is not None:
                    orig4 = src_t
                    newc = "".join(lines[:body_start]) + "void main() {\n" + "".join(lines[body_start:]).rstrip() + "\n}\n"
                    open(os.path.join(proj, target), "w", encoding="utf-8").write(newc)
                    files[target] = newc
                    e2, _ = analyze(fl, proj)
                    parse_left = [e for e in e2 if e["file"] == target and e["code"] in parse_codes]
                    if not parse_left and len(e2) <= len(errs):
                        rep["repaired"].append(target + " (main-wrap)")
                        print(f"   .. {target}: main-wrap -> total {len(errs)}->{len(e2)}", flush=True)
                        errs = e2; mech_fixed = True
                        rep["passes"].append({"pass": p, "file": target, "errors_after": len(errs)})
                    else:
                        open(os.path.join(proj, target), "w", encoding="utf-8").write(orig4)
                        files[target] = orig4
            # Registry-directed call-site rewrite (test-scoped): a test calls
            # a method the registry says the receiver type doesn't have, on a
            # receiver it also can't construct — the CALLER is wrong, but
            # model repair keeps re-emitting the fictional API (measured:
            # MedTrack's getAdherence plateaued 3 errors across 4 passes).
            # Rewrite the assertion to exercise a service contract the test
            # ALREADY stubs, asserting the expected object's binding to the
            # stubbed model — only when intent is established: an expected
            # contract-typed object whose ctor binds a named field to a var
            # passed to the missing call. Otherwise leave it unresolved —
            # never replace a failing assertion with a vacuous one.
            is_test = bool(re.search(r"(^|[\\/])test[\\/]|_test\.dart$", target))
            if is_test and not mech_fixed and target.endswith(".dart"):
                src_t = files.get(target, "")
                lines_t = src_t.splitlines(keepends=True)
                # Scan awaited member calls on locally-declared receivers — the
                # analyzer may flag the CLASS/ctor (undefined_class/function)
                # rather than the method, so drive off the code pattern, not
                # diagnostic codes (measured: getAdherence never surfaced —
                # the unresolved receiver swallowed the member diagnostic).
                for i, line in enumerate(lines_t):
                    cm = re.match(r"\s*final\s+(\w[\w<>,?\s]*)\s+(\w+)\s*=\s*await\s+(\w+)\.(\w+)\s*\(([^)]*)\)", line)
                    if not cm:
                        continue
                    rvar, recv, meth, callargs = cm.group(2), cm.group(3), cm.group(4), cm.group(5)
                    tm = re.search(r"(?:final\s+|const\s+)?([A-Z]\w*)\s+" + re.escape(recv) + r"\s*=", src_t)
                    recv_t = tm.group(1) if tm else None
                    if not recv_t:
                        continue
                    # registry verdict: class declared with members lacking
                    # meth → caller is wrong. Class absent from registry or
                    # with empty members → also caller-wrong (nothing to call).
                    if recv_t in cmembers and meth in cmembers[recv_t]:
                        continue  # method IS in the contract — not this repair
                    if recv_t not in cmembers and recv_t not in decl:
                        continue  # unknown type, no verdict
                    if not (recv_t in cmembers or recv_t in decl):
                        continue
                    i_found = i
                    break
                else:
                    i_found = -1
                if i_found >= 0:
                    i = i_found
                    cm = re.match(r"\s*final\s+(\w[\w<>,?\s]*)\s+(\w+)\s*=\s*await\s+(\w+)\.(\w+)\s*\(([^)]*)\)", lines_t[i])
                    rvar, recv, meth, callargs = cm.group(2), cm.group(3), cm.group(4), cm.group(5)
                    tm = re.search(r"(?:final\s+|const\s+)?([A-Z]\w*)\s+" + re.escape(recv) + r"\s*=", src_t)
                    recv_t = tm.group(1) if tm else None
                    rm = re.match(r"\s*final\s+(\w[\w<>,?\s]*)\s+(\w+)\s*=\s*await\s+", lines_t[i])
                    # a stub the test already wires correctly: when(() => svc.m2())
                    stubs = re.findall(r"when\s*\(\s*(?:\(\)\s*=>\s*)?(\w+)\.(\w+)\s*\(", src_t)
                    stubs = [(s, m2) for s, m2 in stubs
                             if (s in callargs) and (not cmembers or any(m2 in v for v in cmembers.values()))]
                    svc, m2 = stubs[0] if stubs else (None, None)
                    # expected object: 'expect(<rvar>, <expected>)' nearby, and
                    # <expected> is contract-typed w/ a ctor arg bound to a call arg
                    exp_obj, bind_field = None, None
                    if stubs and rm:
                        for j in range(i + 1, min(i + 6, len(lines_t))):
                            em = re.search(r"expect\s*\(\s*" + rm.group(2) + r"\s*,\s*(\w+)\s*\)", lines_t[j])
                            if em:
                                exp_obj = em.group(1)
                                break
                        if exp_obj:
                            ctor = re.search(re.escape(exp_obj) + r"\s*=\s*(\w+)\s*\(([^)]*)\)", src_t)
                            if ctor:
                                expected_t = ctor.group(1)
                                if not cmembers or expected_t in cmembers:
                                    arg_vars = [a.strip().split(".")[0] for a in callargs.split(",") if a.strip()]
                                    for kv in re.finditer(r"(\w+)\s*:\s*(\w+)", ctor.group(2)):
                                        if kv.group(2) in arg_vars:
                                            bind_field = kv.group(1)
                                            break
                    # intent established? stub + contract-typed expectation +
                    # bound field. Otherwise leave unresolved — never replace
                    # a failing assertion with a vacuous one.
                    if stubs and exp_obj and bind_field:
                        orig5 = src_t
                        lines_t[i] = re.sub(r"final\s+\w[\w<>,?\s]*\s+(\w+)\s*=\s*await\s+.*",
                                            f"final serviceData = await {svc}.{m2}();\n", lines_t[i], count=1)
                        for j in range(i + 1, min(i + 6, len(lines_t))):
                            if re.search(r"expect\s*\(", lines_t[j]):
                                ind = re.match(r"\s*", lines_t[j]).group(0)
                                lines_t[j] = f"{ind}expect({exp_obj}.{bind_field}, serviceData.first);\n"
                                break
                        # mocktail-style when(() => svc.m()) is a TYPE error
                        # under mockito (thenAnswer binds to the closure type)
                        body = "".join(lines_t)
                        if "package:mockito" in body and "package:mocktail" not in body:
                            body = re.sub(r"when\s*\(\s*\(\)\s*=>\s*", "when(", body)
                        # drop 'final <T> <recv> = <T>(...);' — recv only for bad call
                        if len(re.findall(r"\b" + re.escape(recv) + r"\b", body)) <= 1:
                            body = re.sub(r"^[^\n]*\b" + re.escape(recv_t) + r"\s+" + re.escape(recv) +
                                          r"\s*=[^\n]*\n", "", body, count=1, flags=re.M)
                        open(os.path.join(proj, target), "w", encoding="utf-8").write(body)
                        files[target] = body
                        e2, _ = analyze(fl, proj)
                        if len(e2) < len(errs):
                            rep["repaired"].append(target + f" (callsite-rewrite {recv_t}.{meth}->{svc}.{m2})")
                            print(f"   .. {target}: callsite-rewrite -> total {len(errs)}->{len(e2)}", flush=True)
                            errs = e2; mech_fixed = True
                            rep["passes"].append({"pass": p, "file": target, "errors_after": len(errs)})
                        else:
                            open(os.path.join(proj, target), "w", encoding="utf-8").write(orig5)
                            files[target] = orig5
            # Contract-arbitrated caller repair: the registry never declared
            # this param on the callee → the CALLER violated the contract.
            # Strip the offending named argument — deterministic, no model
            # call, and kept only if the analyzer confirms improvement.
            strips = caller_strips.get(target)
            if strips and not mech_fixed and target.endswith(".dart"):
                lines = files.get(target, "").splitlines(keepends=True)
                orig3 = "".join(lines); hit = False
                for i2, pname, _cn in strips:
                    if not (0 <= i2 < len(lines)): continue
                    l = lines[i2]
                    if re.search(r"^\s*" + re.escape(pname) + r"\s*:[^,]*,\s*$", l):
                        lines[i2] = ""; hit = True
                    else:
                        nl = re.sub(r"\b" + re.escape(pname) + r"\s*:\s*[^,)]+,\s*", "", l, count=1)
                        if nl == l:
                            nl = re.sub(r",\s*" + re.escape(pname) + r"\s*:\s*[^,)]+", "", l, count=1)
                        if nl != l: lines[i2] = nl; hit = True
                if hit:
                    newc = "".join(lines)
                    open(os.path.join(proj, target), "w", encoding="utf-8").write(newc)
                    files[target] = newc
                    e2, _ = analyze(fl, proj)
                    if len(e2) < len(errs):
                        rep["repaired"].append(target + " (contract-arg-strip)")
                        print(f"   .. {target}: contract-arg-strip -> total {len(errs)}->{len(e2)}", flush=True)
                        errs = e2; mech_fixed = True
                        rep["passes"].append({"pass": p, "file": target, "errors_after": len(errs)})
                    else:
                        open(os.path.join(proj, target), "w", encoding="utf-8").write(orig3)
                        files[target] = orig3
            # Phantom-package coherence (deterministic, before any model call):
            # deps that don't exist on pub.dev are removed from pubspec, and
            # their `package:X/rel.dart` imports are rewritten to the project's
            # own `package:<pkg>/rel.dart` when a matching local file exists —
            # the generator often emits BOTH a phantom dep AND a local file
            # with the same basename (ReportRelay: email_delivery, report_def).
            # Self-imports and imports with no local shadow are stripped;
            # the resulting undefined-type errors surface for normal repair.
            if phantoms and not mech_fixed and os.path.isfile(os.path.join(proj, target)):
                src_p = files.get(target, "")
                orig_p = src_p
                if target == "pubspec.yaml":
                    lines_p = src_p.splitlines(keepends=True)
                    lines_p = [l for l in lines_p
                               if not any(re.match(r"^\s*" + re.escape(ph) + r"\s*:", l) for ph in phantoms)]
                    newc = "".join(lines_p)
                elif target.endswith(".dart"):
                    def _fix_phantom_imp(m2):
                        ph, rel = m2.group(1), m2.group(2)
                        local_rel = "lib/" + rel
                        if local_rel in files and target != local_rel:
                            return f"import 'package:{pkg}/{rel}';"
                        return ""
                    newc = re.sub(
                        r"import\s+'package:(\w+)/([^']+)'\s*;",
                        lambda m2: _fix_phantom_imp(m2) if m2.group(1) in phantoms else m2.group(0),
                        src_p)
                else:
                    newc = src_p
                if newc != orig_p:
                    open(os.path.join(proj, target), "w", encoding="utf-8").write(newc)
                    files[target] = newc
                    e2, _ = analyze(fl, proj)
                    if len(e2) < len(errs):
                        rep["repaired"].append(target + " (phantom-dep-strip)")
                        print(f"   .. {target}: phantom-dep-strip -> total {len(errs)}->{len(e2)}", flush=True)
                        errs = e2; mech_fixed = True
                        rep["passes"].append({"pass": p, "file": target, "errors_after": len(errs)})
                    else:
                        # Phantom strip is required regardless — an invented dep
                        # can NEVER resolve; keeping it blocks analysis forever.
                        # Hold the change but don't count it as a revert either.
                        rep["repaired"].append(target + " (phantom-dep-strip, held)")
                        print(f"   .. {target}: phantom strip held (no immediate gain; required)", flush=True)
            if mech_fixed:
                continue
            # missing_required_argument: when the required param's TYPE is
            # owned by the composition root, inject `name: ServiceLocator.x`
            # at the call site — deterministic, no model call. Measured
            # class: UI files calling TaskList(repository-required ctor).
            if locator_map and target in files and target.endswith(".dart"):
                misses = [e for e in cur if e["code"] == "missing_required_argument"]
                if misses:
                    lines = files[target].splitlines(keepends=True)
                    orig2 = "".join(lines)
                    applied = False
                    for e in misses:
                        pm = re.search(r"parameter '(\w+)'", e["msg"])
                        i = e["line"] - 1
                        if not pm or not (0 <= i < len(lines)): continue
                        pname = pm.group(1)
                        tm = re.search(r"\b([A-Z]\w*)\s*\(", lines[i])
                        if not tm or tm.group(1) not in types: continue
                        t = tm.group(1)
                        ptype = next((pt for n, pt, _nd in types[t]["params"] if n == pname), None)
                        if ptype not in locator_map: continue
                        lines[i] = re.sub(r"\bconst\s+(?=\S*\b" + re.escape(t) + r"\s*\()", "",
                                          lines[i], count=1)
                        lines[i] = re.sub(r"(\b" + re.escape(t) + r"\s*\()",
                                          r"\1" + pname + ": ServiceLocator." + locator_map[ptype] + ", ",
                                          lines[i], count=1)
                        applied = True
                    if applied:
                        newc = "".join(lines)
                        imp = f"import 'package:{pkg}/services/service_locator.dart';"
                        if imp not in newc:
                            im = re.search(r"^import .*;\s*$", newc, re.M)
                            newc = (imp + "\n" + newc) if not im else newc[:im.end()] + "\n" + imp + newc[im.end():]
                        open(os.path.join(proj, target), "w", encoding="utf-8").write(newc)
                        files[target] = newc
                        e2, _ = analyze(fl, proj)
                        if len(e2) < len(errs):
                            rep["repaired"].append(target + " (locator-arg)")
                            print(f"   .. {target}: locator-arg -> total {len(errs)}->{len(e2)}", flush=True)
                            errs = e2
                            rep["passes"].append({"pass": p, "file": target, "errors_after": len(errs)})
                            continue
                        open(os.path.join(proj, target), "w", encoding="utf-8").write(orig2)
                        files[target] = orig2
            # pub_resolution_failed with a named culprit: a declared constraint
            # names a version that doesn't exist (measured: mockito ^6.0.0 when
            # latest is 5.x). `pub add <pkg>` rewrites the entry to a REAL
            # resolvable version — deterministic, no model call.
            if target == "pubspec.yaml" and any(e["code"] == "pub_resolution_failed" for e in cur):
                culprits = []
                for e in cur:
                    if e["code"] != "pub_resolution_failed": continue
                    for cm5 in re.finditer(r"depends on (\w+)|(\w+) \^[\d.]+ (?:which|doesn)", e["msg"]):
                        cn = cm5.group(1) or cm5.group(2)
                        if cn and cn not in ("flutter", pkg, "any", "the"):
                            culprits.append(cn)
                if culprits:
                    # Dep coherence: pub add ONLY verified packages — an
                    # invented culprit goes through the phantom strip instead.
                    real_culprits = [c for c in set(culprits) if pubdev_exists(c)]
                    phantom_culprits = sorted(set(culprits) - set(real_culprits))
                    if phantom_culprits:
                        phantoms = sorted(set(phantoms) | set(phantom_culprits))
                        print(f"   .. pubspec.yaml: culprits not on pub.dev — {phantom_culprits} (phantom path)", flush=True)
                    if real_culprits:
                        # SDK-incompat cascades: a `pub add` on one package
                        # re-solves the WHOLE graph — if a sibling dep also
                        # violates the SDK floor, the single add fails (rc!=0,
                        # previously unchecked). Iterate: add each failure's
                        # named blockers to the add-set until resolution
                        # succeeds or the set stops growing.
                        attempted = set(real_culprits)
                        for _round in range(4):
                            rc, o = sh(f'"{fl}" pub add ' + " ".join(sorted(attempted)), proj, 600)
                            if rc == 0:
                                break
                            # harvest the NEW failure's blocker names
                            for b in re.findall(r"(\w+) [>=^<]*[\d.]+\s+\S*\s*requires SDK|depends on (\w+)", o):
                                bn = b[0] or b[1]
                                if bn and bn not in ("flutter", pkg) and pubdev_exists(bn):
                                    attempted.add(bn)
                        e2, _ = analyze(fl, proj)
                        # Resolution-error gate is pub-get success, not error
                        # count — a fixed resolution UNMASKS the real error
                        # count (measured: 1 phantom error -> 29 real ones).
                        # Rising counts here are progress, not regression.
                        rc_get, _ = sh(f'"{fl}" pub get', proj, 600)
                        if rc_get == 0 and any(e["code"] == "pub_resolution_failed" for e in errs):
                            rep["repaired"].append("pubspec.yaml (resolution: " + ", ".join(sorted(attempted)) + ")")
                            print(f"   .. pubspec.yaml: resolution FIXED {sorted(attempted)} -> {len(e2)} real errors now visible", flush=True)
                            errs = e2
                            rep["passes"].append({"pass": p, "file": "pubspec.yaml", "errors_after": len(errs)})
                            continue
                        if len(e2) < len(errs):
                            rep["repaired"].append("pubspec.yaml (resolution: " + ", ".join(sorted(attempted)) + ")")
                            print(f"   .. pubspec.yaml: resolution fix {sorted(attempted)} -> total {len(errs)}->{len(e2)}", flush=True)
                            errs = e2
                            rep["passes"].append({"pass": p, "file": "pubspec.yaml", "errors_after": len(errs)})
                            continue
                        print(f"   .. pubspec.yaml: resolution fix did not improve — falling back", flush=True)
            if target == "pubspec.yaml" and (missing_pkgs or sdk_dev or pub_dev):
                # sdk: dev deps (flutter_test) can't be pub-added — inject the
                # YAML block; pub.dev dev deps (test) resolve via pub add --dev.
                if sdk_dev:
                    psp = os.path.join(proj, "pubspec.yaml")
                    txt = open(psp, encoding="utf-8").read()
                    blk = "".join(SDK_DEV_DEPS[pk] for pk in sdk_dev
                                  if not re.search(r"^\s*" + re.escape(pk) + r"\s*:", txt, re.M))
                    if blk:
                        if re.search(r"^dev_dependencies:\s*$", txt, re.M):
                            txt = re.sub(r"(^dev_dependencies:\s*$)",
                                         r"\1\n" + blk.rstrip("\n"), txt, count=1, flags=re.M)
                        else:
                            txt = txt.rstrip() + "\ndev_dependencies:\n" + blk
                        open(psp, "w", encoding="utf-8").write(txt)
                rc = 0
                if missing_pkgs:
                    rc, _o = sh(f'"{fl}" pub add ' + " ".join(missing_pkgs), proj, 600)
                if pub_dev:
                    rc2, _o2 = sh(f'"{fl}" pub add --dev ' + " ".join(pub_dev), proj, 600)
                    rc = rc or rc2
                if sdk_dev and not missing_pkgs and not pub_dev:
                    sh(f'"{fl}" pub get', proj, 600)
                e2, _ = analyze(fl, proj)
                if len(e2) < len(errs):
                    rep["repaired"].append("pubspec.yaml (deps: " + ", ".join(missing_pkgs + pub_dev + sdk_dev) + ")")
                    print(f"   .. pubspec.yaml: deps {missing_pkgs + pub_dev + sdk_dev} -> total {len(errs)}->{len(e2)}", flush=True)
                    errs = e2
                    rep["passes"].append({"pass": p, "file": "pubspec.yaml", "errors_after": len(errs)})
                    continue
                print(f"   .. pubspec.yaml: dep fixes did not improve — falling back to model", flush=True)
            if solo_fails.get(target, 0) >= 2:
                # twice reverted solo — don't burn a third identical call;
                # paired repair below still gets a shot with callee context.
                print(f"   .. {target}: solo-fail cap reached — deferred to paired repair", flush=True)
                pass_reverted.append(target)
                continue
            content = files.get(target, "")
            digests = "\n".join(digest_file(f, c) for f, c in files.items() if f != target)[:2400]
            rules = ("Output ONLY the complete corrected file content — no preamble, no fences, no commentary. "
                     "Keep this file's public API stable: do NOT rename or remove classes, methods or fields other files may call — "
                     "fix call sites, add missing imports or parameters instead. "
                     "You MAY add new members (methods, fields, constructor parameters) that callers require. ")
            if target.endswith(".dart"):
                rules += (f"Null-safe Dart 3. Package imports: 'package:{pkg}/<path relative to lib/>' — never 'lib/' inside a package URI. "
                          "No 'part of'/'library' directives. dart:io for File/Directory, dart:typed_data for Uint8List/ByteData, "
                          "package:flutter_test for tests. ")
            if target.endswith((".yaml", ".yml")):
                rules += ("Valid YAML only — real pubspec top-level keys (name, description, version, environment, "
                          "dependencies, dev_dependencies, flutter); declare every package: import the project uses. ")
            loc_used = {t: n for t, n in locator_map.items()
                        if any(t in e["msg"] for e in cur) or re.search(r"\b" + re.escape(t) + r"\s*\(", files.get(target, ""))}
            if loc_used:
                rules += (f"COMPOSITION ROOT — do NOT construct these types directly; use the shared instances from "
                          f"'package:{pkg}/services/service_locator.dart': " +
                          ", ".join(f"ServiceLocator.{n} (type {t})" for t, n in loc_used.items()) +
                          ". Add the import if missing. ")
            if any(e["code"] in ("invalid_assignment", "argument_type_not_assignable") for e in cur):
                rules += ("For type-mismatch errors, the RECEIVING declared type is authoritative — convert the "
                          "assigned/passed VALUE to match it (e.g. assign a path string, .toString(), a conversion); "
                          "do NOT change the declared field or parameter type to match the value. ")
            api_block = api_hints_for(cur, files, resolved_versions(proj))
            if api_block:
                rules += ("RESOLVED PACKAGE APIs BELOW ARE AUTHORITATIVE — they are the actually-installed "
                          "versions from .pub-cache. Match THESE signatures exactly; do NOT call members "
                          "absent from them (they belonged to another version). ")
            prompt = (f"You are repairing one file in a Flutter project that fails `flutter analyze`.\n\n"
                      f"FILE: {target}\n"
                      f"DIAGNOSTICS IN THIS FILE:\n{diags}\n\n"
                      f"CURRENT CONTENT:\n{content}\n\n"
                      f"SIBLING DECLARATIONS (match these signatures; import rather than re-declare):\n{digests}\n\n"
                      + (f"RESOLVED PACKAGE APIs (extracted from the installed versions — match exactly):\n{api_block}\n\n" if api_block else "")
                      + f"RULES: {rules}")
            s, r = req("POST", "/api/make/model/run",
                       {"prompt": prompt, "model": args.model, "maxTokens": 4096}, token=token)
            calls += 1
            newc = clean(r.get("text", "") if s == 200 else "")
            if len(newc) < max(40, len(content) // 4):
                print(f"   .. {target}: empty/short response — skipped", flush=True)
                rep.setdefault("skipped", []).append(target)
                continue
            bak = content
            open(os.path.join(proj, target), "w", encoding="utf-8").write(newc)
            files[target] = newc
            e2, _ = analyze(fl, proj)
            if len(e2) >= len(errs):
                # strict improvement required — a no-op or regression reverts
                open(os.path.join(proj, target), "w", encoding="utf-8").write(bak)
                files[target] = bak
                rep["reverted"].append(target)
                pass_reverted.append(target)
                solo_fails[target] = solo_fails.get(target, 0) + 1
                print(f"   .. {target}: {len(cur)}+{len(dlist)} diags -> REVERTED (total {len(errs)}->{len(e2)})", flush=True)
            else:
                rep["repaired"].append(target)
                print(f"   .. {target}: {len(cur)}+{len(dlist)} diags -> total {len(errs)}->{len(e2)}", flush=True)
                errs = e2
            rep["passes"].append({"pass": p, "file": target, "errors_after": len(errs)})

        # Paired repair: a caller whose single-file fix reverted gets repaired
        # TOGETHER with the callee its diagnostics reference — the model may
        # change both sides of the contract in one shot (measured: 4 UI files
        # deadlocked this way — constructor arg mismatches on both sides).
        for target in pass_reverted:
            if calls >= args.max_calls or target.endswith((".yaml", ".yml")):
                continue
            cur = [e for e in errs if e["file"] == target]
            if not cur:
                continue
            # Candidate callees: sibling files the caller imports. Score each
            # by declared type names appearing in the caller's diagnostics;
            # missing-required-arg msgs name params, not classes, so fall back
            # to all imported siblings when nothing scores.
            imported = re.findall(r"import\s+'(?:package:" + re.escape(pkg) + r"/|\./|/)?([^']+\.dart)'",
                                  files.get(target, ""))
            cand = [f for f in files
                    if f != target and (f in imported or f.endswith("/" + (imported or ["~"])[-1]) or
                                        any(f.endswith("/" + i) or f == i for i in imported))]
            by_f = {}
            for tname, f in decl.items():
                by_f.setdefault(f, []).append(tname)
            scored = sorted(((sum(1 for e in cur for t in by_f.get(f, []) if t in e["msg"]), f)
                             for f in cand), reverse=True)
            mates = [f for sc, f in scored if sc > 0][:2] or cand[:2]
            mates = [f for f in mates if f in files][:2]
            if not mates:
                continue
            pair = [target] + mates
            pdiags = "\n".join(f"  {e['file']}:{e['line']}: {e['msg']} [{e['code']}]"
                               for e in errs if e["file"] in pair)
            digests = "\n".join(digest_file(f, c) for f, c in files.items() if f not in pair)[:1600]
            prompt = (f"You are repairing {len(pair)} files in a Flutter project that fail `flutter analyze` TOGETHER — "
                      f"their errors are cross-file contract mismatches (callers and callees disagree on signatures).\n\n"
                      f"DIAGNOSTICS ACROSS THESE FILES:\n{pdiags}\n\n" +
                      "\n\n".join(f"FILE: {f}\n{files.get(f,'')}" for f in pair) +
                      f"\n\nOTHER SIBLING DECLARATIONS (unchangeable):\n{digests}\n\n"
                      f"RULES: Pick ONE consistent API and make every file match it — you may change call sites AND signatures "
                      f"inside this set, but keep the public API used by OTHER files stable. Output each file as '### <path>' "
                      f"then the complete corrected content in a fenced block. No preamble. Null-safe Dart 3; imports "
                      f"'package:{pkg}/<path relative to lib/>' (never 'lib/' inside); no 'part of'/'library' directives.")
            s, r = req("POST", "/api/make/model/run",
                       {"prompt": prompt, "model": args.model, "maxTokens": 8192}, token=token)
            calls += 1
            text = r.get("text", "") if s == 200 else ""
            baks = {f: files.get(f, "") for f in pair}
            changed = 0
            for f in pair:
                mm = re.search(re.escape("### " + f) + r"\n```[\w+-]*\n([\s\S]*?)\n?```", text)
                if mm:
                    nc = clean(mm.group(1))
                    if len(nc) >= 40:
                        open(os.path.join(proj, f), "w", encoding="utf-8").write(nc)
                        files[f] = nc
                        changed += 1
            if not changed:
                print(f"   .. pair {'+'.join(pair)}: unparseable response — skipped", flush=True)
                continue
            e2, _ = analyze(fl, proj)
            if len(e2) >= len(errs):
                for f, b in baks.items():
                    open(os.path.join(proj, f), "w", encoding="utf-8").write(b)
                    files[f] = b
                rep["reverted"].append("+".join(pair))
                print(f"   .. pair {'+'.join(pair)}: REVERTED (total {len(errs)}->{len(e2)})", flush=True)
            else:
                rep["repaired"].append("+".join(pair))
                print(f"   .. pair {'+'.join(pair)}: total {len(errs)}->{len(e2)}", flush=True)
                errs = e2
            rep["passes"].append({"pass": p, "file": "+".join(pair), "errors_after": len(errs)})

    e_final, w_final = analyze(fl, proj)
    rep["final_errors"] = e_final and len(e_final) or 0
    rep["final_warnings"] = w_final
    rep["model_calls"] = calls
    rep["final_error_list"] = e_final
    print(f"== FINAL: {rep['final_errors']} errors, {w_final} warnings, {calls} model calls", flush=True)

    if rep["final_errors"] == 0 and args.build:
        # Entry-point integrity — the analyzer cannot flag a MISSING main(),
        # and `flutter create` masks it with a counter template whose build
        # compiles the scaffold instead of the app (measured: ShelfScan
        # generated 9 files and no lib/main.dart; its 'build' was vacuous).
        # Synthesize a real entry point via the bounded repair channel, then
        # flag scaffold-template mains so a vacuous compile can never read
        # as a delivered application. `files` only exists if a repair pass
        # ran — a clean-on-arrival artifact skips the loop, so reload the
        # authoritative post-repair state from disk.
        files = {f: open(os.path.join(proj, f), encoding="utf-8").read()
                 for f in dart_files(proj) if os.path.isfile(os.path.join(proj, f))}
        mains = [c for p, c in files.items() if p.endswith(".dart") and re.search(r"void\s+main\s*\(", c)]
        # A reported artifact can itself contain the flutter-create counter
        # template (an earlier workdir walk reports every file, main.dart
        # included) — 'void main' present does NOT mean a real entry point.
        rep["entry_point"] = (
            "scaffold_template" if any("_counter" in c or "You have pushed the button" in c for c in mains)
            else "generated" if mains else "missing")
        if rep["entry_point"] in ("missing", "scaffold_template") and calls < args.max_calls:
            csumm = "\n".join(f"{p}: {s}" for p, s in cj.items())[:1800] if args.contracts else ""
            # The files main.dart wires are few and small — give the model
            # their real sources (constructors, getters, async factories)
            # rather than lossy digests. Smallest-first so the core fits.
            srcs, budget = [], 9000
            for f, c in sorted(files.items(), key=lambda kv: len(kv[1])):
                if f == "lib/main.dart" or not f.endswith(".dart"):
                    continue
                if len(srcs) < 3 or len(c) <= budget:
                    srcs.append(f"FILE {f}:\n{c}")
                    budget -= len(c)
            digests = "\n\n".join(srcs)
            # The scaffold widget test (or any sibling test) may already pump a
            # root widget by name — a synthesized main that names its root
            # anything else, or gives it required args, fails analyze on the
            # TEST file. Detect the expected invocation and pin the signature.
            test_src = "\n".join(c for p, c in files.items()
                                 if p.startswith("test/") and p.endswith(".dart"))
            root_call = re.search(r"pumpWidget\(\s*(?:const\s+)?(\w+)\s*\(([^)]*)\)", test_src)
            root_rule = ""
            if root_call and not root_call.group(2).strip():
                root_rule = (f" The existing widget test invokes `const {root_call.group(1)}()` "
                             f"with NO arguments — name the root widget {root_call.group(1)} and "
                             f"give it a const constructor with no required parameters; perform "
                             f"async service initialization inside the widget tree (FutureBuilder "
                             f"or async initState) so that no-arg const construction stays valid.")
            prompt = (f"Write ONLY lib/main.dart for the Flutter project '{pkg}' — the manifest "
                      f"omitted the entry point.\n\nFILE CONTRACTS:\n{csumm}\n\n"
                      f"SIBLING SOURCES (exact signatures — do not invent others):\n{digests}\n\n"
                      f"RULES: void main() must construct the root widget and every service it "
                      f"needs using ONLY the declared signatures — await async factories/services "
                      f"inside main() before runApp (add WidgetsFlutterBinding.ensureInitialized() "
                      f"when awaiting). A const ctor on the root widget is allowed only if its "
                      f"constructor is const in the sibling source.{root_rule} imports use "
                      f"'package:{pkg}/<path under lib/>'. Output the complete file in one fenced "
                      f"dart block. No preamble.")
            # One initial attempt + one diagnostics-feedback retry. Synthesis
            # failures are constraint-following errors (required ctor args,
            # static-vs-instance access, the test's pinned root signature) —
            # the analyzer output names each violation, so a single retry with
            # the diagnostics attached rescues most misses without growing the
            # call budget. Still bounded by args.max_calls.
            prev = files.get("lib/main.dart")
            feedback = ""
            cand_errors = None
            unparseable = 0
            for _attempt in range(2):
                if _attempt and calls >= args.max_calls:
                    break
                s, r = req("POST", "/api/make/model/run",
                           {"prompt": prompt + feedback, "model": args.model,
                            "maxTokens": 4096}, token=token)
                calls += 1
                text = r.get("text", "") if s == 200 else ""
                mm = re.search(r"```[\w+-]*\n([\s\S]*?)\n?```", text)
                if not (mm and re.search(r"void\s+main\s*\(", mm.group(1))):
                    unparseable += 1
                    continue
                os.makedirs(os.path.join(proj, "lib"), exist_ok=True)
                cand = clean(mm.group(1))
                open(os.path.join(proj, "lib", "main.dart"), "w", encoding="utf-8").write(cand)
                files["lib/main.dart"] = cand
                e2, _ = analyze(fl, proj)
                if len(e2) == 0:
                    rep["entry_point"] = "synthesized"
                    rep["repaired"].append("lib/main.dart (synthesized entry point)")
                    print("   .. lib/main.dart: synthesized entry point, still 0 errors", flush=True)
                    break
                cand_errors = e2
                feedback = ("\n\nYOUR PREVIOUS ATTEMPT produced these analyzer errors — "
                            "fix every one, output the corrected complete file:\n" +
                            "\n".join(f"  {e['file']}:{e['line']}: {e['msg']} [{e['code']}]"
                                      for e in e2[:8]))
            if rep["entry_point"] != "synthesized" and (cand_errors or unparseable):
                if prev is None:
                    mp0 = os.path.join(proj, "lib", "main.dart")
                    if os.path.isfile(mp0):
                        os.remove(mp0)
                    files.pop("lib/main.dart", None)
                else:
                    open(os.path.join(proj, "lib", "main.dart"), "w", encoding="utf-8").write(prev)
                    files["lib/main.dart"] = prev
                rep["entry_point"] = "synthesis_reverted"
                rep["entry_point_errors"] = (
                    [f"{e['file']}:{e['line']}: {e['msg']}" for e in cand_errors[:6]]
                    if cand_errors else ["model returned no parseable fenced main.dart"])
                rep["reverted"].append("lib/main.dart (synthesized entry point)")
                print(f"   .. lib/main.dart: synthesis reverted "
                      f"({len(cand_errors) if cand_errors else 'unparseable'} errors)", flush=True)
        rep["model_calls"] = calls  # synthesis consumed calls after the FINAL snapshot
        try:
            import yaml as _y
            pkg2 = _y.safe_load(open(os.path.join(proj, "pubspec.yaml"), encoding="utf-8").read()).get("name", "app")
        except Exception:
            pkg2 = "app"
        crc, co = sh(f'"{fl}" create --project-name {pkg2} --platforms=windows,web .', proj, 300)
        # If create had to supply main.dart, it supplied the counter template —
        # a passing build then compiles scaffold code, not the app.
        mp = os.path.join(proj, "lib", "main.dart")
        if rep["entry_point"] in ("missing", "synthesis_reverted") and os.path.isfile(mp):
            mc = open(mp, encoding="utf-8", errors="replace").read()
            if "_counter" in mc or "You have pushed the button" in mc:
                rep["entry_point"] = "scaffold_template"
        rep["create"] = {"rc": crc, "tail": (co[:800] + "\n…TRUNC…\n" + co[-300:]) if len(co) > 1200 else co}
        # web is the toolchain-independent compile gate (Dart kernel + bundle);
        # windows additionally exercises plugin C++ builds — measured:
        # connectivity_plus's Windows plugin fails on its own headers with
        # VS2026 regardless of app code quality.
        rep["build"] = {}
        for plat in ("web", "windows"):
            rc, o = sh(f'"{fl}" build {plat} --release', proj, 1200)
            rep["build"][plat] = "pass" if rc == 0 else f"fail rc={rc}"
            # Tool crashes put the exception at the TOP of output; compiler
            # errors sit at the BOTTOM — capture both ends.
            rep[f"build_tail_{plat}"] = (o[:1500] + "\n…TRUNC…\n" + o[-500:]) if len(o) > 2000 else o
            print(f"== build {plat}: {rep['build'][plat]}", flush=True)

    open(os.path.join(HERE, "scaffold_repair", f"repair_report_{stamp}.json"), "w")\
        .write(json.dumps(rep, indent=2))
    print(json.dumps({k: rep[k] for k in ["final_errors", "final_warnings", "model_calls",
                                          "repaired", "reverted"]}, indent=2), flush=True)


if __name__ == "__main__":
    main()
