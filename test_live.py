#!/usr/bin/env python3
"""Live-server tests for api-testing-agent.

Boots the real app (python3 app.py on a scratch port) and
exercises it over HTTP against the real public API
jsonplaceholder.typicode.com (no key needed).

Run: python3 test_live.py   (exit 0 = all pass)
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 8931
BASE = "http://127.0.0.1:%d" % PORT
PASSED = 0
FAILED = []


def check(name, cond, extra=""):
    global PASSED
    if cond:
        PASSED += 1
        print("PASS %s" % name)
    else:
        FAILED.append(name)
        print("FAIL %s %s" % (name, extra))


def req(method, path, payload=None, raw=False):
    data = json.dumps(payload).encode() if payload is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            body = resp.read()
            return resp.status, (body if raw else json.loads(
                body.decode("utf-8")))
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            return e.code, json.loads(body.decode("utf-8"))
        except Exception:
            return e.code, body
    except Exception as e:
        return 0, {"error": str(e)}


def wait_up(proc, tries=30):
    for _ in range(tries):
        try:
            with urllib.request.urlopen(BASE + "/api/status",
                                        timeout=5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.5)
    return False


# clean slate
data_file = os.path.join(HERE, "data", "tests.json")
if os.path.exists(data_file):
    os.unlink(data_file)

env = dict(os.environ, PORT=str(PORT))
proc = subprocess.Popen([sys.executable, "app.py"], cwd=HERE, env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True)
try:
    check("live: server boots", wait_up(proc), "server did not come up")

    code, body = req("GET", "/", raw=True)
    check("live: GET / serves HTML", code == 200 and
          b"API Testing Agent" in body, str(code))
    code, body = req("GET", "/api/status")
    check("live: status endpoint", code == 200 and body.get("ok") is True,
          str(body))

    # --- full live run against jsonplaceholder ---
    payload = {
        "base_url": "https://jsonplaceholder.typicode.com",
        "endpoints": "GET /users 200 id,name,email\n"
                     "GET /users/1 200 id,name\n"
                     "GET /posts/1 200 userId,id,title,body\n"
                     "GET /comments/1 200 postId,id,name,email,body",
        "auth_type": "none",
        "latency_ms": 5000,
        "run_live": True,
        "error_probe": True,
    }
    code, body = req("POST", "/api/tests", payload)
    check("live: POST /api/tests 200", code == 200, str(body)[:300])
    res = body.get("result", {})
    check("live: ran live", res.get("ran_live") is True)
    check("live: 4 results",
          len((res.get("run") or {}).get("results", [])) == 4,
          str(res)[:300])
    results = (res.get("run") or {}).get("results", [])
    check("live: all 4 endpoints pass",
          all(r["passed"] for r in results),
          json.dumps(results, indent=1)[:800])
    check("live: score high on healthy API",
          res.get("score", 0) >= 90, "score=%s" % res.get("score"))
    check("live: error probe proper 404",
          (res.get("run") or {}).get("probe", {}).get("proper_404") is True,
          str((res.get("run") or {}).get("probe")))
    check("live: generated code present",
          "ENDPOINTS" in (res.get("generated_code") or ""))
    check("live: only flag is no_write_methods (reads-only suite)",
          [f["code"] for f in res.get("flags", [])]
          == ["no_write_methods"], str(res.get("flags")))

    # --- POST write endpoint (sandbox egress is variably slow:
    # assert the status check, not the latency check) ---
    code, body = req("POST", "/api/tests", dict(
        payload,
        endpoints='POST /posts 201 title,body,userId | '
                  '{"title":"foo","body":"bar","userId":1}',
        latency_ms=20000))
    res_post = body.get("result", {})
    r_post = (res_post.get("run") or {}).get("results", [{}])[0]
    status_check = [c for c in r_post.get("checks", [])
                    if c["name"] == "status == 201"]
    check("live: POST returns 201 (or honest timeout)",
          (r_post.get("status") == 201 and status_check
           and status_check[0]["pass"])
          or r_post.get("kind") == "timeout",
          str(r_post)[:300])

    # --- failing fixture: wrong expected status + missing key ---
    bad = dict(payload, endpoints="GET /users/1 404 id\n"
               "GET /posts/1 200 nope_key_xyz")
    code, body = req("POST", "/api/tests", bad)
    res2 = body.get("result", {})
    check("live: failing fixture scores low",
          res2.get("score", 100) < 75, "score=%s" % res2.get("score"))
    check("live: status_mismatch flag",
          any(f["code"] == "status_mismatch" for f in res2.get("flags", [])),
          str(res2.get("flags")))
    check("live: missing_key flag",
          any(f["code"] == "missing_key" for f in res2.get("flags", [])),
          str(res2.get("flags")))

    # --- suite-only (no live run) ---
    code, body = req("POST", "/api/tests",
                     dict(payload, run_live=False))
    res3 = body.get("result", {})
    check("live: suite-only score 0", res3.get("score") == 0)
    check("live: suite-only not_run_live flag",
          any(f["code"] == "not_run_live" for f in res3.get("flags", [])))

    # --- SSRF: localhost base is blocked, not fetched ---
    code, body = req("POST", "/api/tests", dict(
        payload, base_url="http://127.0.0.1:9999",
        endpoints="GET /users 200 id"))
    res4 = body.get("result", {})
    r4 = (res4.get("run") or {}).get("results", [{}])[0]
    check("live: localhost run blocked",
          r4.get("kind") == "blocked" and not r4.get("passed"),
          str(r4)[:300])
    check("live: blocked_host flag",
          any(f["code"] == "blocked_host" for f in res4.get("flags", [])))

    # --- validation errors ---
    code, body = req("POST", "/api/tests",
                     dict(payload, base_url=""))
    check("live: empty base_url -> 400", code == 400, str(body))
    code, body = req("POST", "/api/tests",
                     dict(payload, endpoints="FETCH /users"))
    check("live: bad endpoint line -> 400", code == 400, str(body))
    code, body = req("POST", "/api/tests", {"base_url": "x"})
    check("live: missing endpoints -> 400", code == 400, str(body))

    # --- save / reopen / delete / export ---
    code, body = req("POST", "/api/tests/save", {"result": res})
    check("live: save 200", code == 200 and body.get("ok"), str(body))
    eid = body.get("id")
    code, body = req("GET", "/api/tests")
    check("live: list shows saved run",
          any(i["id"] == eid for i in body.get("items", [])), str(body))
    code, body = req("GET", "/api/test/" + eid)
    check("live: reopen saved run",
          code == 200 and body.get("entry", {}).get("id") == eid,
          str(body)[:200])
    code, body = req("GET", "/api/export/%s?fmt=md" % eid, raw=True)
    check("live: export md", code == 200 and
          b"API Test Report" in (body if isinstance(body, bytes)
                                 else b""), str(code))
    code, body = req("GET", "/api/export/%s?fmt=py" % eid, raw=True)
    check("live: export py = runnable script", code == 200 and
          b"ENDPOINTS" in (body if isinstance(body, bytes) else b""),
          str(code))
    code, body = req("GET", "/api/export/%s?fmt=json" % eid)
    check("live: export json", code == 200 and
          body.get("id") == eid, str(body)[:200])
    code, body = req("GET", "/api/export/%s?fmt=bogus" % eid)
    check("live: export bad fmt -> 400", code == 400, str(body))

    # --- generated script from the live result actually runs ---
    with open("/tmp/api-testing-agent-test_api.py", "w") as f:
        f.write(res["generated_code"])
    env2 = dict(os.environ,
                API_TEST_BASE_URL="https://jsonplaceholder.typicode.com")
    r = subprocess.run([sys.executable,
                        "/tmp/api-testing-agent-test_api.py"],
                       capture_output=True, text=True, timeout=60,
                       env=env2)
    check("live: generated test_api.py passes on jsonplaceholder",
          r.returncode == 0, r.stdout + r.stderr)

    code, body = req("POST", "/api/tests/delete", {"id": eid})
    check("live: delete saved run", code == 200 and body.get("ok"),
          str(body))
    code, body = req("GET", "/api/test/" + eid)
    check("live: deleted run 404s", code == 404, str(body))

    # --- malformed stored entry -> 400 on export ---
    with open(data_file, "w") as f:
        json.dump([{"id": "bad1", "created": 1, "title": "bad",
                    "result": {"score": "not-a-number"}}], f)
    code, body = req("GET", "/api/export/bad1?fmt=md")
    check("live: malformed stored entry -> 400", code == 400,
          str(body))
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
    if os.path.exists(data_file):
        os.unlink(data_file)
    if os.path.exists("/tmp/api-testing-agent-test_api.py"):
        os.unlink("/tmp/api-testing-agent-test_api.py")

print("\n%d passed, %d failed" % (PASSED, len(FAILED)))
sys.exit(1 if FAILED else 0)
