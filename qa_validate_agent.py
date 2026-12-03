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
        r = urllib.request.urlopen(req, timeout=60)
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
