#!/usr/bin/env python3
"""Simulation (offline) tests for api-testing-agent engine.

Run: python3 test_sim.py   (exit 0 = all pass)
No network needed except localhost loopback for the
generated-code test.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import at_engine as E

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


def expect_error(name, fn):
    try:
        fn()
    except ValueError:
        check(name, True)
        return
    except Exception as e:
        check(name, False, "(wrong exc: %r)" % e)
        return
    check(name, False, "(no error raised)")


BASE_PAYLOAD = {
    "base_url": "https://jsonplaceholder.typicode.com",
    "endpoints": "GET /users 200 id,name,email\nGET /users/1 200 id",
    "auth_type": "none",
    "latency_ms": 2000,
    "run_live": False,
    "error_probe": True,
}

# ---- parse_inputs ----
inp = E.parse_inputs(dict(BASE_PAYLOAD))
check("parse: base_url kept", inp["base_url"] ==
      "https://jsonplaceholder.typicode.com")
check("parse: 2 endpoints", len(inp["endpoints"]) == 2)
check("parse: default status 200",
      E.parse_inputs(dict(BASE_PAYLOAD, endpoints="GET /users"))[
          "endpoints"][0]["expected_status"] == 200)
check("parse: keys split",
      inp["endpoints"][0]["expected_keys"] == ["id", "name", "email"])
check("parse: POST body JSON",
      E.parse_inputs(dict(BASE_PAYLOAD, endpoints=(
          'POST /posts 201 title | {"title":"x"}')))["endpoints"][0][
          "body"] == {"title": "x"})
check("parse: bare host gets https",
      E.parse_inputs(dict(BASE_PAYLOAD, base_url="example.com"))[
          "base_url"] == "https://example.com")
check("parse: nested key allowed",
      E.parse_inputs(dict(BASE_PAYLOAD, endpoints="GET /u 200 address.city"))[
          "endpoints"][0]["expected_keys"] == ["address.city"])
expect_error("parse: empty base_url",
             lambda: E.parse_inputs(dict(BASE_PAYLOAD, base_url="")))
expect_error("parse: no endpoints",
             lambda: E.parse_inputs(dict(BASE_PAYLOAD, endpoints="")))
expect_error("parse: bad method line",
             lambda: E.parse_inputs(dict(BASE_PAYLOAD,
                                         endpoints="FETCH /users")))
expect_error("parse: path without slash",
             lambda: E.parse_inputs(dict(BASE_PAYLOAD,
                                         endpoints="GET users")))
expect_error("parse: bad status",
             lambda: E.parse_inputs(dict(BASE_PAYLOAD,
                                         endpoints="GET /users 99")))
expect_error("parse: bad key chars",
             lambda: E.parse_inputs(dict(BASE_PAYLOAD,
                                         endpoints="GET /users 200 id;name")))
expect_error("parse: invalid body JSON",
             lambda: E.parse_inputs(dict(
                 BASE_PAYLOAD,
                 endpoints="POST /x 201 | {bad json")))
expect_error("parse: bearer without token",
             lambda: E.parse_inputs(dict(BASE_PAYLOAD, auth_type="bearer")))
expect_error("parse: basic without pass",
             lambda: E.parse_inputs(dict(BASE_PAYLOAD, auth_type="basic",
                                         auth_user="u")))
expect_error("parse: apikey without value",
             lambda: E.parse_inputs(dict(BASE_PAYLOAD, auth_type="apikey",
                                         auth_header="X-K")))
expect_error("parse: latency too small",
             lambda: E.parse_inputs(dict(BASE_PAYLOAD, latency_ms=10)))
expect_error("parse: latency not a number",
             lambda: E.parse_inputs(dict(BASE_PAYLOAD, latency_ms="fast")))
expect_error("parse: >30 endpoints",
             lambda: E.parse_inputs(dict(
                 BASE_PAYLOAD,
                 endpoints="\n".join("GET /p%d" % i for i in range(31)))))
check("parse: comment + blank lines skipped",
      len(E.parse_inputs(dict(BASE_PAYLOAD, endpoints=(
          "# note\n\nGET /users 200 id\n")))["endpoints"]) == 1)

# ---- SSRF guard ----
expect_error("guard: localhost blocked",
             lambda: E._guard_url("http://127.0.0.1:8000/x"))
expect_error("guard: 10.x blocked",
             lambda: E._guard_url("http://10.0.0.5/x"))
expect_error("guard: metadata IP blocked",
             lambda: E._guard_url("http://169.254.169.254/latest/meta-data/"))
expect_error("guard: 192.168 blocked",
             lambda: E._guard_url("http://192.168.1.1/x"))
check("guard: public IP allowed",
      E._guard_url("http://8.8.8.8/x") == "8.8.8.8")

# ---- _check_endpoint (offline fixtures) ----
ep = {"method": "GET", "path": "/users", "expected_status": 200,
      "expected_keys": ["id", "name"], "body": None}
good = {"ok": True, "status": 200, "content_type": "application/json",
        "elapsed_ms": 120, "size": 50,
        "raw": b'[{"id":1,"name":"A"}]'}
checks, diag = E._check_endpoint(ep, good, 2000)
check("check: all pass", all(c["pass"] for c in checks),
      str(checks))
check("check: 6 checks incl keys", len(checks) == 6, str(len(checks)))
bad_status = dict(good, status=404)
checks, _ = E._check_endpoint(ep, bad_status, 2000)
check("check: status mismatch flagged",
      not [c for c in checks if c["name"] == "status == 200"][0]["pass"])
slow = dict(good, elapsed_ms=5000)
checks, _ = E._check_endpoint(ep, slow, 2000)
check("check: slow flagged",
      not [c for c in checks if "latency" in c["name"]][0]["pass"])
missing = dict(good, raw=b'[{"id":1}]')
checks, _ = E._check_endpoint(ep, missing, 2000)
check("check: missing key flagged",
      not [c for c in checks if "name" in c["name"]][0]["pass"])
nonjson = dict(good, content_type="text/html",
               raw=b"<html>not json</html>")
checks, _ = E._check_endpoint(ep, nonjson, 2000)
check("check: non-JSON flagged",
      not [c for c in checks if c["name"] == "valid JSON"][0]["pass"])
blocked = {"ok": False, "kind": "blocked",
           "error": "refusing non-public host: x (127.0.0.1)",
           "elapsed_ms": 0, "size": 0}
checks, diag = E._check_endpoint(ep, blocked, 2000)
check("check: blocked -> single failing check",
      len(checks) == 1 and not checks[0]["pass"])
check("check: nested key via list item",
      E._nested_get([{"address": {"city": "Pune"}}], "address.city"))
check("check: nested key missing",
      not E._nested_get([{"address": {}}], "address.city"))

# ---- score / flags (synthetic run) ----
def _mk_run(results, probe=None):
    return {"results": results, "probe": probe}


def _mk_result(status, ms, passed, keys_ok=True):
    checks = [
        {"name": "reachable", "pass": True, "detail": "ok"},
        {"name": "status == 200", "pass": status == 200,
         "detail": "got %s" % status},
        {"name": "latency <= 2000 ms", "pass": ms <= 2000,
         "detail": "%d ms" % ms},
        {"name": "valid JSON", "pass": True, "detail": "parsed OK"},
        {"name": "key 'id' present", "pass": keys_ok, "detail": "found"},
    ]
    return {"method": "GET", "path": "/users", "expected_status": 200,
            "status": status, "elapsed_ms": ms, "size": 10,
            "checks": checks,
            "passed": passed, "diagnosis": "x", "snippet": "",
            "kind": None}


inp2 = E.parse_inputs(dict(BASE_PAYLOAD, run_live=True))
score, factors = E._score(inp2, _mk_run(
    [_mk_result(200, 100, True), _mk_result(200, 150, True)],
    probe={"proper_404": True, "status": 404, "detail": "HTTP 404"}))
check("score: all pass + probe >= 90", score >= 90, str(score))
check("score: 6 factors", len(factors) == 6, str(len(factors)))
check("score: weights sum 100",
      sum(f["weight"] for f in factors) == 100)
score2, _ = E._score(inp2, _mk_run(
    [_mk_result(200, 100, True), _mk_result(500, 3000, False)],
    probe={"proper_404": False, "status": 200, "detail": "HTTP 200"}))
check("score: half failing < 75", score2 < 75, str(score2))
score3, f3 = E._score(inp2, None)
check("score: no live run = 0", score3 == 0)
check("score: no-run factor explains", "not run live" in f3[0]["name"])
check("grade: A/B/C/D/F",
      (E.grade(95), E.grade(80), E.grade(65), E.grade(45),
       E.grade(10)) == ("A", "B", "C", "D", "F"))

res = E.generate(E.parse_inputs(dict(BASE_PAYLOAD, run_live=False)))
check("generate: no-run score 0", res["score"] == 0)
check("generate: not_run_live flag",
      any(f["code"] == "not_run_live" for f in res["flags"]))
check("generate: suite has checks",
      all(len(s["checks"]) >= 3 for s in res["suite"]))
check("generate: code has no secrets",
      "API_TEST_TOKEN" in res["generated_code"] and
      "sk-" not in res["generated_code"])
flags = E._flags(
    E.parse_inputs(dict(BASE_PAYLOAD, endpoints=(
        "GET /users 200\nGET /users 200"))),
    None, 0)
check("flags: duplicate endpoint",
      any(f["code"] == "duplicate_endpoint" for f in flags))
check("flags: no write methods",
      any(f["code"] == "no_write_methods" for f in flags))
check("flags: no expected keys",
      any(f["code"] == "no_expected_keys" for f in flags))

# ---- generated code actually runs (local server) ----
class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = (b'[{"id":1,"name":"A"}]' if self.path == "/users"
                else b'{"id":1,"name":"A"}')
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        ln = int(self.headers.get("Content-Length", 0))
        self.rfile.read(ln)
        body = b'{"id":101,"title":"foo","body":"bar","userId":1}'
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
try:
    code = E.generate_test_code(E.parse_inputs({
        "base_url": "http://127.0.0.1:%d" % port,
        "endpoints": "GET /users 200 id,name\n"
                     "POST /posts 201 title,userId | "
                     '{"title":"foo","userId":1}',
        "auth_type": "none", "latency_ms": 5000}))
    with tempfile.NamedTemporaryFile("w", suffix=".py",
                                    delete=False) as f:
        f.write(code)
        path = f.name
    r = subprocess.run([sys.executable, path], capture_output=True,
                       text=True, timeout=30)
    check("gen-code: passes against local server", r.returncode == 0,
          r.stdout + r.stderr)
    check("gen-code: prints PASS lines",
          "PASS GET /users" in r.stdout and "PASS POST /posts" in r.stdout)
    # failing variant: wrong expected status
    code2 = E.generate_test_code(E.parse_inputs({
        "base_url": "http://127.0.0.1:%d" % port,
        "endpoints": "GET /users 201 id",
        "auth_type": "none", "latency_ms": 5000}))
    with tempfile.NamedTemporaryFile("w", suffix=".py",
                                    delete=False) as f:
        f.write(code2)
        path2 = f.name
    r2 = subprocess.run([sys.executable, path2], capture_output=True,
                        text=True, timeout=30)
    check("gen-code: fails on wrong status", r2.returncode == 1,
          r2.stdout + r2.stderr)
    check("gen-code: FAIL line names the check",
          "FAIL GET /users" in r2.stdout and "201" in r2.stdout)
    os.unlink(path)
    os.unlink(path2)
finally:
    srv.shutdown()

# ---- validate_polish ----
run = {"results": [
    {"diagnosis": "All checks passed — HTTP 200 in 120 ms."},
    {"diagnosis": "Failed: status == 200 (got HTTP 404)"}]}
result = {"summary": "Ran 2 endpoint(s) against https://x.test: "
          "1 passed, 1 failed. API health 55/100 (grade D).",
          "run": run, "llm_used": False}
good_reply = json.dumps({
    "summary": "2 endpoints were tested against https://x.test: "
    "1 passed and 1 failed, giving a health score of 55 out "
    "of 100 (grade D).",
    "diagnoses": [
        "Every check passed — the endpoint returned HTTP 200 "
        "in 120 ms.",
        "The endpoint failed: it returned HTTP 404 instead of "
        "the expected status 200."]})
pol, used = E.validate_polish(good_reply, result, {})
check("polish: good reply accepted (3 units)", used == 3, str(used))
check("polish: llm_used set", pol["llm_used"] is True)
check("polish: wrong count rejected",
      E.validate_polish(json.dumps({"summary": "x", "diagnoses": ["y"]}),
                        result, {})[1] == 0)
check("polish: invented number rejected",
      E.validate_polish(json.dumps({
          "summary": "Ran 9 endpoints: 1 passed. Health 99/100.",
          "diagnoses": ["All checks passed — HTTP 200 in 120 ms.",
                        "Failed: status == 200 (got HTTP 404)"]}),
          result, {})[1] == 0)
check("polish: echo rejected",
      E.validate_polish(json.dumps({
          "summary": result["summary"],
          "diagnoses": [r["diagnosis"] for r in run["results"]]}),
          result, {})[1] == 0)
check("polish: AI tell with punctuation rejected",
      E.validate_polish(json.dumps({
          "summary": "Furthermore, the API health is 55/100 (grade D) "
          "after 2 endpoints: 1 passed, 1 failed.",
          "diagnoses": ["All checks passed — HTTP 200 in 120 ms.",
                        "Failed: status == 200 (got HTTP 404)"]}),
          result, {})[1] == 0)
check("polish: new URL rejected",
      E.validate_polish(json.dumps({
          "summary": "See https://evil.test for details. Ran 2 "
          "endpoint(s): 1 passed, 1 failed. Health 55/100 (grade D).",
          "diagnoses": ["All checks passed — HTTP 200 in 120 ms.",
                        "Failed: status == 200 (got HTTP 404)"]}),
          result, {})[1] == 0)
check("polish: fenced JSON accepted",
      E.validate_polish("```json\n%s\n```" % good_reply,
                        result, {})[1] == 3)
check("polish: garbage rejected",
      E.validate_polish("not json at all", result, {})[1] == 0)
check("polish: per-unit mixed fallback (1 good, 2 bad)",
      E.validate_polish(json.dumps({
          "summary": "2 endpoints were tested: 1 passed and 1 "
          "failed, giving a health score of 55 out of 100 (grade D).",
          "diagnoses": ["All checks passed — HTTP 200 in 120 ms.",
                        "Failed: status == 200 (got HTTP 404)"]}),
          result, {})[1] == 1)
check("polish: no live run -> 0",
      E.validate_polish(good_reply, {"summary": "x", "run": None},
                        {})[1] == 0)

# ---- export ----
md = E.export_text({"base_url": "https://x.test", "score": 55,
                    "summary": "s", "factors": [],
                    "suite": [{"method": "GET", "path": "/u",
                               "expected_status": 200}],
                    "run": None, "flags": []}, "md")
check("export: md renders", "# API Test Report" in md)
txt = E.export_text({"base_url": "https://x.test", "score": 55,
                     "summary": "s", "factors": [], "suite": [],
                     "run": None, "flags": []}, "txt")
check("export: txt renders", "API TEST REPORT" in txt)
expect_error("export: bad fmt",
             lambda: E.export_text({}, "pdf"))

print("\n%d passed, %d failed" % (PASSED, len(FAILED)))
sys.exit(1 if FAILED else 0)
