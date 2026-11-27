import argparse, glob, hashlib, json, os, shutil, subprocess, sys, time
try: sys.stdout.reconfigure(encoding="utf-8", errors="replace"); sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception: pass
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scaffold_repair import req, which  # reuse API + toolchain helpers

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
AGENT_VERSION = "agent-1.1"


def script_sha256(fn):
    fp = os.path.join(HERE, fn)
    try:
        return hashlib.sha256(open(fp, "rb").read()).hexdigest()[:12]
    except Exception:
        return None


def validator_stamp(evidence):
    """Which validator actually ran — recorded inside stages.validation so a
    local-agent report and a GHA-agent report can't silently claim the same
    check coverage on different code."""
    stamp = {"agent_version": AGENT_VERSION,
             "scripts": {fn: script_sha256(fn) for fn in
                         ("scaffold_build_agent.py", "scaffold_repair.py",
                          "scaffold_node_check.py")}}
    evidence.setdefault("validation", {})["validator"] = stamp
    return evidence

def sha256_files(files):
    h = hashlib.sha256()
    for p in sorted(files):
        h.update(p.encode("utf-8")); h.update(b"\0")
        h.update(files[p].encode("utf-8")); h.update(b"\0")
    return h.hexdigest()

def req2(m, p, b=None, key=None, token=None):
    """req() with service-key support — CI auth is x-internal-key, not a user JWT."""
    import urllib.request, urllib.error
    h = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
    if key: h["x-internal-key"] = key
    elif token: h["Authorization"] = "Bearer " + token
    try:
        r = urllib.request.urlopen(urllib.request.Request(
            "https://pantherahive.com" + p, method=m,
            data=json.dumps(b).encode() if b is not None else None,
            headers=h), timeout=120)
        return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try: return e.code, json.loads(e.read() or b"{}")
        except Exception: return e.code, {}

def classify_residual(errs):
    """Bucket residual analyzer errors by root cause — separates 'dependency/
    config miss' from 'cross-file contract drift' from 'missing functionality'
    so repair-quality measurement isn't a bare count."""
    dep = contract = trivial = missing = 0
    CONTRACT = ("missing_required_argument", "undefined_named_parameter",
                "argument_type_not_assignable", "invalid_assignment",
                "undefined_method", "undefined_getter", "undefined_setter",
                "undefined_function", "undefined_class", "undefined_constructor",
                "not_enough_positional_arguments", "extra_positional_arguments",
                "undefined_identifier", "undefined_super_member", "wrong_number_of_type_arguments")
    for e in errs or []:
        c = e.get("code", "")
        if c in ("uri_does_not_exist", "uri_doesnt_exist", "pub_resolution_failed",
                 "depend_on_referenced_packages", "non_existent_file"):
            dep += 1
        elif c in CONTRACT:
            contract += 1
        elif c.startswith("const") or c in ("expected_token", "missing_identifier",
                                           "unterminated_string", "illegal_assignment_to_non_assignable"):
            trivial += 1
        elif c in ("undefined_widget", "missing_implementation", "concrete_class_with_abstract_member"):
            missing += 1
        else:
            contract += 1
    return {"dependency": dep, "contract_drift": contract, "trivial_syntax": trivial,
            "missing_functionality": missing}

def process_run(args, key, token, c):
    """Validate+repair one claimed run and report verified content."""
    run_id = c["runId"]
    files = {f["path"]: f["content"] for f in c["files"]}
    framework = c.get("framework")
    print(f"claimed run {run_id}: {len(files)} files, framework={framework}", flush=True)

    # Flutter layout normalization — a manifest emitted before the lib/
    # constraint lands Dart files at root (data/, services/, ui/) whose
    # package: URIs can never resolve. Moving under lib/ fixes the URIs
    # without touching content (measured cascade: run af2dccee).
    if framework == "flutter":
        moved = {}
        for p, content in files.items():
            np = p
            if p.endswith(".dart") and not p.startswith(("lib/", "test/")):
                np = "lib/" + p
            moved[np] = content
        if set(moved) != set(files):
            print(f"lib/ normalization applied to {len(files)} paths", flush=True)
            files = moved

    workdir = os.path.join(HERE, "agent_workdir", run_id)
    os.makedirs(workdir, exist_ok=True)
    for p, content in files.items():
        dest = os.path.join(workdir, p)
        os.makedirs(os.path.dirname(dest) or workdir, exist_ok=True)
        open(dest, "w", encoding="utf-8").write(content)
    # Preserve the original artifact as delivered by generation — repair
    # happens on this workdir copy; originals stay in execution_files until
    # the report overwrites them with verified content.
    # The original manifest is evidence too: 'did the generator emit a valid
    # project' is a separate question from 'did repair rescue it'.
    pubspec_orig = ""
    psp = os.path.join(workdir, "pubspec.yaml")
    if os.path.isfile(psp):
        pubspec_orig = open(psp, encoding="utf-8", errors="replace").read()[:6000]
    evidence = {"dependency_resolution": {"pubspec_original": pubspec_orig},
                "validation": {}, "repair": {}}

    if framework == "flutter":
        fl = which("flutter")
        if not fl: print("flutter not on PATH"); sys.exit(1)
        rc = subprocess.run(f'"{fl}" pub get', cwd=workdir, shell=True,
                            capture_output=True, text=True, timeout=600,
                            encoding="utf-8", errors="replace").returncode
        evidence["dependency_resolution"]["initial_pub_get"] = "pass" if rc == 0 else f"fail rc={rc}"
        # Contract registry → repair arbitration. Written outside the file
        # walk (scaffold_repair/ is excluded from reported artifacts).
        cpath = os.path.join(HERE, "scaffold_repair", f"contracts_{run_id}.json")
        os.makedirs(os.path.dirname(cpath), exist_ok=True)
        open(cpath, "w", encoding="utf-8").write(json.dumps(c.get("contracts") or {}))
        rep = subprocess.run([sys.executable, os.path.join(HERE, "scaffold_repair.py"),
                              "--dir", workdir, "--model", args.model, "--build",
                              "--max-calls", "45", "--max-passes", "5",
                              "--contracts", cpath],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=7200)
        print(rep.stdout[-4000:], flush=True)
        if rep.stderr: print(rep.stderr[-1000:], file=sys.stderr, flush=True)
        reports = sorted(glob.glob(os.path.join(HERE, "scaffold_repair", "repair_report_*.json")),
                         key=os.path.getmtime)
        if not reports: print("no repair report produced"); sys.exit(1)
        r = json.load(open(reports[-1], encoding="utf-8"))
        # Stale-report guard: the report must belong to THIS claim's workdir —
        # a crashed run leaves an older run's report on disk.
        if os.path.abspath(r.get("source", "")) != os.path.abspath(workdir):
            print("stale repair report:", r.get("source"), "!=", workdir); sys.exit(1)
        rep_dir = r["workdir"]
        # Honest final dependency state — the analyzer result can mask it.
        fpg = subprocess.run(f'"{fl}" pub get', cwd=rep_dir, shell=True,
                             capture_output=True, text=True, timeout=600,
                             encoding="utf-8", errors="replace").returncode
        evidence["dependency_resolution"]["final_pub_get"] = "pass" if fpg == 0 else f"fail rc={fpg}"
        evidence["dependency_resolution"]["manifest_valid"] = not any(
            "sanitized" in m for m in r.get("mechanical", []))
        b = r.get("build", {})
        # Entry-point truth — 'missing'/'scaffold_template' means flutter
        # create supplied the counter app: a passing build compiled the
        # scaffold, not the generated application (measured: ShelfScan had
        # no lib/main.dart — builds must not count as app verification).
        ep = r.get("entry_point", "generated")
        # First-pass analyzer truth — the generator's unassisted output,
        # measured separately from what repair later rescues.
        init_e = next((p.get("errors") for p in r.get("passes", [])
                       if p.get("phase") == "start"), None)
        evidence["validation"] = {
            "analyze_errors": r["final_errors"], "analyze_warnings": r["final_warnings"],
            "initial_errors": init_e,
            "build": b,
            "entry_point": ep,
            "build_tails": {k: r.get(f"build_tail_{k}") for k in ("web", "windows") if r.get(f"build_tail_{k}")},
            "validation_passed": r["final_errors"] == 0,
            "build_passed": bool(b) and all(b.get(k) == "pass" for k in ("web", "windows"))
                            and ep not in ("missing", "synthesis_reverted", "scaffold_template"),
            "residual_error_classes": classify_residual(r.get("final_error_list")),
        }
        evidence["repair"] = {
            "model_calls": r["model_calls"], "passes": r["passes"],
            "repaired": r["repaired"], "reverted": r["reverted"],
            "repair_completed": True,
            # Diagnostics captured when a synthesized entry point was
            # reverted — explains WHY the run is not delivery-ready.
            "entry_point_errors": r.get("entry_point_errors"),
        }
        files = {}
        for root, _, fns in os.walk(rep_dir):
            for fn in fns:
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, rep_dir).replace("\\", "/")
                if rel.startswith(("build/", ".dart_tool/", "windows/", "web/", ".git/",
                                   "scaffold_repair", "agent_workdir")): continue
                try: files[rel] = open(full, encoding="utf-8").read()
                except Exception: pass
    else:
        # Node toolchain lane — gen_node-api and any node-shaped scaffold
        # (package.json or .js/.mjs/.cjs present). node --check every file,
        # close the import graph (missing files synthesized via model),
        # declare undeclared deps, npm install for honest resolution evidence.
        node_shaped = framework == "node-api" or any(
            p.endswith((".js", ".cjs", ".mjs")) or p == "package.json" for p in files)
        if node_shaped:
            node, npm = shutil.which("node"), shutil.which("npm")
            if not node or not npm:
                print("node/npm not on PATH"); sys.exit(1)
            evidence["dependency_resolution"]["package_json_original"] = \
                files.get("package.json", "")[:4000]
            rep = subprocess.run([sys.executable, os.path.join(HERE, "scaffold_node_check.py"),
                                  "--dir", workdir, "--model", args.model,
                                  "--max-calls", "30", "--max-passes", "4"],
                                 capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=3600)
            print(rep.stdout[-4000:], flush=True)
            if rep.stderr: print(rep.stderr[-1000:], file=sys.stderr, flush=True)
            reports = sorted(glob.glob(os.path.join(HERE, "scaffold_repair", "repair_report_node_*.json")),
                             key=os.path.getmtime)
            if not reports: print("no node repair report produced"); sys.exit(1)
            r = json.load(open(reports[-1], encoding="utf-8"))
            # Same stale-report guard as the flutter lane.
            if os.path.abspath(r.get("source", "")) != os.path.abspath(workdir):
                print("stale node repair report:", r.get("source"), "!=", workdir); sys.exit(1)
            rep_dir = r["workdir"]
            inst = r.get("install") or {}
            evidence["dependency_resolution"]["final_install"] = inst.get("final")
            evidence["dependency_resolution"]["install_tail"] = inst.get("tail")
            evidence["dependency_resolution"]["manifest_valid"] = r.get("manifest_valid")
            ep = r.get("entry_point", "missing")
            # build_passed: every check clean AND deps resolved AND a real
            # entry point — never declared ready merely because generation ran.
            evidence["validation"] = {
                "analyze_errors": r["final_errors"], "analyze_warnings": 0,
                "initial_errors": r.get("initial_errors"),
                "entry_point": ep,
                "install": inst,
                "residual_error_classes": {
                    c: sum(1 for e in r.get("final_error_list") or [] if e.get("code") == c)
                    for c in sorted({e.get("code") for e in (r.get("final_error_list") or [])})},
                "runtime_load": r.get("runtime_load"),
                "runtime_load_tail": r.get("runtime_load_tail"),
                "validation_passed": r["final_errors"] == 0,
                # runtime_load counts only when it actually ran — 'skipped'
                # (no install/deps) must not double-punish an install failure.
                # For an API deliverable 'serving' is the contract: a module
                # that loads but never listens ('load_only') is not usable.
                "build_passed": r["final_errors"] == 0
                                and inst.get("final") == "pass"
                                and ep not in (None, "missing")
                                and r.get("runtime_load") in ("serving", "skipped"),
            }
            evidence["repair"] = {
                "model_calls": r["model_calls"], "passes": r["passes"],
                "repaired": r["repaired"], "reverted": r["reverted"],
                "mechanical": r.get("mechanical"),
                "repair_completed": True,
            }
            # M5.6d — runnable-API product gate: a serving artifact whose
            # primary routes fail is not a working API (measured: artifacts
            # served while their only route crashed on first request). After
            # the serving tier converges, run the functional suite (pg-mem
            # disposable DB, auth/write/resilience probes) on the final
            # rep_dir — the exact bytes reported below. Its own bounded
            # repair may still rescue defects; functional_passed becomes a
            # delivery_ready leg for this lane.
            functional = {"ran": False}
            if framework == "node-api":
                serving_ok = (r["final_errors"] == 0 and inst.get("final") == "pass"
                              and ep not in (None, "missing")
                              and r.get("runtime_load") == "serving")
                if serving_ok:
                    ft0 = time.time()
                    try:
                        frep = subprocess.run([sys.executable,
                                               os.path.join(HERE, "scaffold_node_functest.py"),
                                               "--dir", rep_dir, "--model", args.model],
                                              capture_output=True, text=True, encoding="utf-8",
                                              errors="replace", timeout=3600)
                        print(frep.stdout[-4000:], flush=True)
                        if frep.stderr: print(frep.stderr[-1000:], file=sys.stderr, flush=True)
                    except subprocess.TimeoutExpired:
                        frep = None
                        print("functest timed out (3600s) — failing closed", flush=True)
                    freports = [p for p in
                                sorted(glob.glob(os.path.join(HERE, "scaffold_functest",
                                                              "functest_report_*.json")),
                                       key=os.path.getmtime)
                                if os.path.getmtime(p) >= ft0 - 2]
                    fr = json.load(open(freports[-1], encoding="utf-8")) if freports else None
                    # Same stale-report guard as the check lane, plus the
                    # mtime bound above (a timed-out run leaves only an older
                    # report for this same rep_dir — must not count).
                    if fr and os.path.abspath(fr.get("source", "")) == os.path.abspath(rep_dir):
                        functional = {
                            "ran": True, "passed": bool(fr.get("functional_passed")),
                            "passed_count": sum(1 for t in fr.get("tests", []) if t.get("pass")),
                            "total": len(fr.get("tests", [])),
                            "tests": [{"name": t["name"], "pass": t["pass"],
                                       "status": t["status"], "expect": t.get("expect")}
                                      for t in fr.get("tests", [])],
                            "env_diag": fr.get("env_diag"),
                            "model_calls": fr.get("model_calls"),
                            "repaired": fr.get("repairs"), "reverted": fr.get("reverted"),
                            "validator": fr.get("validator"),
                        }
                    else:
                        functional = {"ran": True, "passed": False,
                                      "error": "functest produced no usable report"}
                else:
                    functional = {"ran": False,
                                  "reason": "serving gate not satisfied — functional tier requires a serving artifact"}
                evidence["validation"]["functional"] = functional
            files = {}
            for root, _, fns in os.walk(rep_dir):
                for fn in fns:
                    full = os.path.join(root, fn)
                    rel = os.path.relpath(full, rep_dir).replace("\\", "/")
                    if rel.startswith(("node_modules/", ".git/")) or rel.endswith(".mjs_twin.mjs") \
                            or os.path.basename(rel).startswith(("_pgshim", "_loadcheck", "_destruct",
                                                                 "_memprobe", "_functest")):
                        continue
                    try: files[rel] = open(full, encoding="utf-8").read()
                    except Exception: pass
        else:
            print(f"framework {framework}: no toolchain lane yet — reporting unverified")
            evidence["validation"] = {"note": "no toolchain lane for this framework"}

    digest = sha256_files(files)
    validator_stamp(evidence)
    # The checker's own stamp (check_version + its script hash) rides beside
    # the agent stamp when the node lane produced a report.
    checker_stamp = (locals().get("r") or {}).get("validator") if isinstance(locals().get("r"), dict) else None
    if checker_stamp:
        evidence.setdefault("validation", {}).setdefault("validator", {}).update(checker_stamp)
    print(f"reporting {len(files)} files sha256={digest}", flush=True)
    s, rr = req2("POST", "/api/internal/scaffold-report",
                 {"runId": run_id, "files": files, "evidence": evidence, "sha256": digest},
                 key=key or None, token=token)
    print("report:", s, json.dumps(rr)[:600], flush=True)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default="", help="runId; omit to drain the pending queue")
    ap.add_argument("--key", default=os.environ.get("PANTHERAHIVE_INTERNAL_KEY", ""),
                    help="service key (x-internal-key); JWT login used if absent")
    ap.add_argument("--model", default=MODEL)
    args = ap.parse_args()

    token = None
    if not args.key:
        s, d = req("POST", "/api/auth/login",
                   {"email": os.environ.get("RG_EMAIL", "rgf51795220210@pantherahive.test"),
                    "password": os.environ.get("RG_PASSWORD", "Gate1234!")})
        token = d.get("token")
        if not token: print("login failed:", s, d); sys.exit(1)

    # Queue-drain mode: a specific --run processes once; no --run means
    # claim-next in a loop until the pending queue is empty — one dispatch
    # drains all parked runs, so dispatch-on-handoff never loses work.
    single = bool(args.run)
    while True:
        s, c = req2("POST", "/api/internal/scaffold-claim",
                    {"runId": args.run, "agent": f"gha-{os.environ.get('GITHUB_RUN_ID') or os.getpid()}"},
                    key=args.key or None, token=token)
        if c.get("nothing_pending"):
            print("queue drained — nothing pending" if not single else "nothing pending")
            break
        if s != 200 or not c.get("ok"):
            print("claim failed:", s, c); sys.exit(1)
        process_run(args, args.key, token, c)
        if single: break
        args.run = ""  # claim-next on the next drain iteration

if __name__ == "__main__":
    main()
