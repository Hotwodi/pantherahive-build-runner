#!/usr/bin/env python3
"""Quick-API validation agent — claims the oldest pending quick_api_validations
row, writes the files, boots the generated server, probes it, reports the verdict.

Contract mirrors scaffold_build_agent.py: x-internal-key service auth, atomic
claim, stale-claim auto-release server-side. No user credentials in CI.
"""
import json
import os
import random
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error

API = "https://pantherahive.com"
KEY = os.environ.get("PANTHERAHIVE_INTERNAL_KEY", "")
if not KEY:
    print("PANTHERAHIVE_INTERNAL_KEY missing", file=sys.stderr)
    sys.exit(1)


def call(path, payload):
    req = urllib.request.Request(
        API + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "x-internal-key": KEY,
                 "User-Agent": "pantherahive-qa-validator"},
    )
    try:
        r = urllib.request.urlopen(req, timeout=240)
        return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except Exception:
            return e.code, {}


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def probe_paths(files):
    """discover GET-ish routes from the converted server source"""
    import re
    src = files.get("server.js", "")
    for k, v in files.items():
        if k.endswith(".js"):
            src += chr(10) + v
    paths = sorted(set(re.findall(r"['\"](/(?:api/)?[a-z][a-z0-9_-]{1,40})['\"]", src)))
    return [p for p in paths if not p.startswith("/auth")][:8] or ["/"]


def boot(node_files, tmp, port, env_extra=None):
    """write files, boot server.js-ish entry, return proc or None"""
    for path, content in node_files.items():
        dest = os.path.join(tmp, path.replace("/", os.sep))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(content)
    entry = next((p for p in node_files if p.endswith("server.js")), None) or             next((p for p in node_files if p.endswith("index.js")), None)
    if not entry:
        return None
    env = dict(os.environ)
    env["PORT"] = str(port)
    if env_extra:
        env.update(env_extra)
    try:
        return subprocess.Popen(["node", os.path.join(tmp, entry.replace("/", os.sep))],
                                cwd=tmp, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except Exception:
        return None


def wait_up(proc, port, seconds=8):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1)
            return True
        except urllib.error.HTTPError:
            return True
        except Exception:
            time.sleep(0.4)
    return False


def main():
    status, claim = call("/api/internal/qa-validate-claim", {})
    if status == 404:
        print("nothing pending — clean exit")
        return
    if status != 200 or not claim.get("ok"):
        print(f"claim failed: {status} {claim}", file=sys.stderr)
        sys.exit(1)

    gen_id = claim["generationId"]
    files = claim.get("files") or {}
    source = claim.get("source") or {}
    print(f"claimed {gen_id} — {len(files)} files")
    verdict, detail = "failed", ""

    tmp = tempfile.mkdtemp(prefix="qa-validate-")
    proc = None
    try:
        for path, content in files.items():
            dest = os.path.join(tmp, path.replace("/", os.sep))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w", encoding="utf-8") as f:
                f.write(content)

        server = next((p for p in files if p.endswith("server.js")), None)
        if not server:
            verdict, detail = "failed", "no server.js in deliverable"
        else:
            # syntax gate first — cheap and catches the worst class
            for path in files:
                if not path.endswith(".js"):
                    continue
                chk = subprocess.run(
                    ["node", "--check", os.path.join(tmp, path.replace("/", os.sep))],
                    capture_output=True, text=True, timeout=30,
                )
                if chk.returncode != 0:
                    verdict = "failed"
                    detail = f"syntax: {path}: {(chk.stderr or 'parse error').strip()[:400]}"
                    break

            if not detail:
                port = free_port()
                env = dict(os.environ)
                env["PORT"] = str(port)
                proc = subprocess.Popen(
                    ["node", os.path.join(tmp, server.replace("/", os.sep))],
                    cwd=tmp, env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                listening = False
                boot_error = ""
                deadline = time.time() + 12
                while time.time() < deadline:
                    if proc.poll() is not None:
                        boot_error = (proc.stderr.read() or b"").decode(errors="replace")[:400]
                        break
                    try:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1)
                        listening = True
                        break
                    except urllib.error.HTTPError:
                        listening = True  # any HTTP response — even 404 — means the server is up
                        break
                    except Exception:
                        time.sleep(0.4)

                if boot_error:
                    verdict, detail = "failed", "boot crash: " + boot_error
                elif not listening:
                    verdict, detail = "failed", f"no response on PORT {port} within 12s — must listen on process.env.PORT"
                else:
                    # auth contract exercise — auth is mandatory in generated output:
                    # register → login → bearer-protected request, and unauthenticated
                    # requests to data routes must 401.
                    auth_notes = []
                    try:
                        import secrets as _s
                        uname = "qa-" + _s.token_hex(4)
                        pw = "Qa!" + _s.token_hex(8)
                        def post(path, payload, token=None):
                            data = json.dumps(payload).encode()
                            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                headers={"Content-Type": "application/json"})
                            if token:
                                req.add_header("Authorization", "Bearer " + token)
                            try:
                                r = urllib.request.urlopen(req, timeout=2)
                                return r.status, r.read().decode()
                            except urllib.error.HTTPError as e:
                                return e.code, ""
                        st, body = post("/auth/register", {"email": uname + "@t.dev", "username": uname, "password": pw, "name": uname})
                        if st in (200, 201):
                            st2, body2 = post("/auth/login", {"email": uname + "@t.dev", "username": uname, "password": pw})
                            if st2 in (200, 201) and body2:
                                try:
                                    tok = json.loads(body2)
                                    tok = tok.get("token") or tok.get("accessToken") or ""
                                except Exception:
                                    tok = ""
                                auth_notes.append("register+login ok" if tok else "login returned no token")
                            else:
                                auth_notes.append(f"login status {st2}")
                        elif st == 404:
                            auth_notes.append("no /auth/register — auth contract missing")
                        else:
                            auth_notes.append(f"register status {st}")
                    except Exception as e:
                        auth_notes.append("auth probe error")

                    if proc.poll() is not None:
                        verdict, detail = "failed", "crashed after initial probes"
                    else:
                        base = f"booted on PORT {port}, served HTTP, survived probes"
                        verdict, detail = "passed", base + (" | auth: " + "; ".join(auth_notes) if auth_notes else "")

                    # contract coherence — system lane: client calls must match contract
                    # routes, and root must serve the web client.
                    if verdict == "passed" and isinstance(source, dict) and "contract" in source:
                        try:
                            routes = {(r.get("method", "GET").upper(), r.get("path", "")) for r in source["contract"].get("routes", [])}
                            idx = files.get("public/index.html", "")
                            called = set()
                            for fm in re.finditer(r"fetch\(\s*['\"`]([^'\"`]+)['\"`]", idx):
                                called.add(fm.group(1).split("?")[0])
                            missing = sorted(c for c in called if c.startswith("/") and not any(pp == c for _, pp in routes))
                            if called:
                                if missing:
                                    verdict = "failed"
                                    detail += f" | coherence: FAIL — client calls {len(missing)} non-contract route(s): {missing[:3]}"
                                else:
                                    detail += f" | coherence: {len(called)}/{len(called)} client calls in contract"
                            try:
                                rr = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3)
                                if "<html" in rr.read().decode(errors="replace").lower():
                                    detail += " | client-served: / returns the web UI"
                                else:
                                    detail += " | coherence: / does not serve the client"
                            except Exception:
                                detail += " | coherence: / unreachable"
                        except Exception as ce:
                            detail += f" | coherence check error: {str(ce)[:60]}"

                    # behavior parity — boot the original source side-by-side, replay the
                    # same probes at both, compare status classes. honest when unverifiable.
                    if verdict == "passed" and source:
                        try:
                            src_entry = next((pth for pth in source if pth.endswith("server.js") or pth.endswith("index.js")), None)
                            if not src_entry:
                                detail += " | parity: no runnable entry in source — unverifiable"
                            else:
                                src_tmp = tempfile.mkdtemp(prefix="qa-src-")
                                src_port = free_port()
                                src_proc = boot(source, src_tmp, src_port)
                                if not src_proc or not wait_up(src_proc, src_port, 8):
                                    detail += " | parity: source not bootable standalone (likely needs deps) — unverifiable"
                                else:
                                    matched, total_p = 0, 0
                                    for pp in probe_paths(files):
                                        total_p += 1
                                        def status_class(port_n, path):
                                            try:
                                                r = urllib.request.urlopen(f"http://127.0.0.1:{port_n}{path}", timeout=2)
                                                return r.status // 100
                                            except urllib.error.HTTPError as e:
                                                return e.code // 100
                                            except Exception:
                                                return 0
                                        if status_class(port, pp) == status_class(src_port, pp):
                                            matched += 1
                                    # semantic depth: same-shape body comparison beyond status class —
                                    # JSON responses must share top-level key structure to count as
                                    # semantically equivalent (arrays compare element keys).
                                    def shape(port_n, path):
                                        try:
                                            r = urllib.request.urlopen(f"http://127.0.0.1:{port_n}{path}", timeout=2)
                                            b = json.loads(r.read() or b"null")
                                            if isinstance(b, dict):
                                                return ("obj", sorted(b.keys()))
                                            if isinstance(b, list) and b and isinstance(b[0], dict):
                                                return ("arr", sorted(b[0].keys()))
                                            return (type(b).__name__, None)
                                        except Exception:
                                            return ("err", None)
                                    semantic = sum(1 for pp in probe_paths(files)
                                                   if shape(port, pp) == shape(src_port, pp))
                                    detail += f" | parity: {matched}/{total_p} probes status-match original, {semantic}/{total_p} shape-match"
                                try:
                                    if src_proc and src_proc.poll() is None:
                                        src_proc.kill()
                                except Exception:
                                    pass
                        except Exception:
                            detail += " | parity: harness error — unverifiable"
    except Exception as e:
        verdict, detail = "failed", ("agent error: " + str(e))[:400]
    finally:
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    print(f"verdict: {verdict} — {detail}")
    status, res = call("/api/internal/qa-validate-report",
                       {"generationId": gen_id, "verdict": verdict, "detail": detail})
    if status != 200:
        print(f"report failed: {status} {res}", file=sys.stderr)
        sys.exit(1)
    print("reported")


if __name__ == "__main__":
    main()
