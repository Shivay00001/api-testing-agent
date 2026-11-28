#!/usr/bin/env python3
"""api-testing-agent — core engine. Stdlib only.

API base URL + endpoint list (method/path/expected status/
expected JSON keys) + auth type -> a generated test suite
(status, schema, latency checks) as a runnable stdlib
Python script, a live run report (pass/fail per endpoint,
response-time table), a 0-100 API health score with
visible factors, and flags with fixes.

Rule-based core works with zero keys. Optional LLM polish
rewrites the summary and per-endpoint diagnosis strings
only — strictly validated PER UNIT (same count/order,
Counter-based number retention, no new URLs/emails, no
echo, no prompt leak, no AI tells). A bad unit falls back
silently to its rule text. Scores, flags, check results
and generated code are NEVER polished.

Secrets (bearer token / basic password / API key) are used
only in memory for the live run. They are NEVER stored in
saved entries and NEVER appear in the generated test
script (env-var placeholders instead).
"""
import difflib
import ipaddress
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

MAX_ENDPOINTS = 30
FETCH_TIMEOUT = 15
MAX_BODY = 2 * 1024 * 1024
DEFAULT_LATENCY_MS = 2000

METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
AUTH_TYPES = {"none", "bearer", "basic", "apikey"}

_AI_TELLS = [
    r"\bas an ai\b", r"\bas a language model\b", r"\bfurthermore\b",
    r"\bmoreover\b", r"\bin conclusion\b", r"\bdelve\b",
    r"\btestament to\b", r"\bseamless\b", r"\bleverage\b",
    r"\bholistic\b", r"\bcutting.edge\b", r"\bgame.changer\b",
    r"\bunlock the potential\b", r"\bin today'?s (digital|fast)",
    r"\bit'?s important to note\b", r"\bnotably\b",
]
_AI_TELL_RES = [re.compile(p, re.I) for p in _AI_TELLS]
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_PROMPT_LEAK_WORDS = {"system prompt", "json object", "rewrite the",
                       "as instructed", "following instructions",
                       "the prompt", "polish", "llm"}


# ---------------------------------------------------------------- inputs
def parse_inputs(payload):
    """Validate raw form payload -> clean input dict.
    Raises ValueError with a human message on bad input."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    base_url = str(payload.get("base_url") or "").strip()
    if not base_url:
        raise ValueError("base_url is required (e.g. "
                         "https://jsonplaceholder.typicode.com)")
    if "://" not in base_url:
        base_url = "https://" + base_url
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("base_url must be a valid http(s) URL")
    base_url = base_url.rstrip("/")

    raw_eps = str(payload.get("endpoints") or "").strip()
    if not raw_eps:
        raise ValueError("at least one endpoint line is required "
                         "(e.g. GET /users 200 id,name,email)")
    endpoints = _parse_endpoint_lines(raw_eps)
    if not endpoints:
        raise ValueError("no parseable endpoint lines — use "
                         "METHOD /path [status] [key1,key2]")
    if len(endpoints) > MAX_ENDPOINTS:
        raise ValueError("at most %d endpoints per run" % MAX_ENDPOINTS)

    auth_type = str(payload.get("auth_type") or "none").strip().lower()
    if auth_type not in AUTH_TYPES:
        raise ValueError("auth_type must be one of: "
                         + ", ".join(sorted(AUTH_TYPES)))
    auth = {"type": auth_type}
    if auth_type == "bearer":
        token = str(payload.get("auth_token") or "").strip()
        if not token:
            raise ValueError("bearer auth needs auth_token")
        auth["token"] = token
    elif auth_type == "basic":
        user = str(payload.get("auth_user") or "").strip()
        pw = str(payload.get("auth_pass") or "")
        if not user or not pw:
            raise ValueError("basic auth needs auth_user and auth_pass")
        auth["user"], auth["pass"] = user, pw
    elif auth_type == "apikey":
        name = str(payload.get("auth_header") or "").strip()
        value = str(payload.get("auth_value") or "").strip()
        if not name or not value:
            raise ValueError("api-key auth needs auth_header and "
                             "auth_value")
        auth["header"], auth["value"] = name, value

    try:
        latency_ms = int(payload.get("latency_ms") or DEFAULT_LATENCY_MS)
    except (TypeError, ValueError):
        raise ValueError("latency_ms must be a whole number of ms")
    if latency_ms < 100 or latency_ms > 60000:
        raise ValueError("latency_ms must be between 100 and 60000")

    return {
        "base_url": base_url,
        "endpoints": endpoints,
        "auth": auth,
        "latency_ms": latency_ms,
        "run_live": bool(payload.get("run_live")),
        "error_probe": bool(payload.get("error_probe", True)),
        "polish": bool(payload.get("polish")),
    }


_LINE_RE = re.compile(
    r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(\S+)"
    r"(?:\s+(\d{3}))?(?:\s+([A-Za-z_][A-Za-z0-9_.,\- ]*?))?\s*$", re.I)


def _parse_endpoint_lines(raw):
    endpoints = []
    for lineno, line in enumerate(raw.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        body = None
        if "|" in line:
            line, body_raw = line.split("|", 1)
            line = line.strip()
            body_raw = body_raw.strip()
            if body_raw:
                try:
                    body = json.loads(body_raw)
                except json.JSONDecodeError:
                    raise ValueError(
                        "line %d: body after | must be valid JSON"
                        % lineno)
        m = _LINE_RE.match(line)
        if not m:
            raise ValueError(
                "line %d: could not parse — use METHOD /path "
                "[status] [key1,key2]" % lineno)
        method, path, status, keys = m.groups()
        if not path.startswith("/"):
            raise ValueError("line %d: path must start with /" % lineno)
        expected = int(status) if status else 200
        if expected < 100 or expected > 599:
            raise ValueError("line %d: status must be 100-599" % lineno)
        key_list = []
        if keys:
            key_list = [k.strip() for k in keys.split(",") if k.strip()]
            for k in key_list:
                if not re.match(r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*$",
                                k):
                    raise ValueError(
                        "line %d: bad expected key %r (use letters, "
                        "digits, underscore, dots for nesting)" % (lineno, k))
        endpoints.append({
            "method": method.upper(),
            "path": path,
            "expected_status": expected,
            "expected_keys": key_list,
            "body": body,
        })
    return endpoints


# ---------------------------------------------------------------- SSRF guard
# Explicitly blocked ranges. NOTE: the CGNAT / shared-address
# ranges 100.64.0.0/10 and 198.18.0.0/15 are deliberately NOT
# in this list — this sandbox's resolver maps public hosts
# into 198.18/15 and egress goes via proxy; neither range can
# reach localhost or the LAN.
_BLOCKED_NETS = [
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),  # link-local (cloud metadata!)
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("255.255.255.255/32"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("ff00::/8"),
    ipaddress.ip_network("2001:db8::/32"),
]


def _guard_url(url):
    """Reject non-public targets (SSRF guard)."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname
    if not host:
        raise ValueError("could not parse host from url")
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise ValueError("could not resolve host: %s" % host)
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if any(ip in net for net in _BLOCKED_NETS):
            raise ValueError("refusing non-public host: %s (%s)"
                             % (host, ip))
    return host


def _auth_headers(auth):
    headers = {"User-Agent": "api-testing-agent/1.0",
               "Accept": "application/json"}
    t = auth["type"]
    if t == "bearer":
        headers["Authorization"] = "Bearer " + auth["token"]
    elif t == "basic":
        import base64
        raw = ("%s:%s" % (auth["user"], auth["pass"])).encode("utf-8")
        headers["Authorization"] = ("Basic "
                                    + base64.b64encode(raw).decode())
    elif t == "apikey":
        headers[auth["header"]] = auth["value"]
    return headers


def _fetch_one(base_url, ep, auth):
    """One live request. Returns a fetch dict; never raises for
    HTTP-level problems (those become check results)."""
    url = base_url + ep["path"]
    t0 = time.time()
    try:
        _guard_url(url)
    except ValueError as e:
        return {"ok": False, "error": str(e), "kind": "blocked",
                "elapsed_ms": 0, "size": 0}
    data = None
    headers = _auth_headers(auth)
    if ep.get("body") is not None:
        data = json.dumps(ep["body"]).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=ep["method"],
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
            raw = resp.read(MAX_BODY + 1)
            status = resp.status
            ctype = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        try:
            raw = e.read(MAX_BODY + 1)
        except Exception:
            raw = b""
        return {"ok": False, "error": "HTTP %d" % e.code,
                "kind": "http", "status": e.code,
                "content_type": e.headers.get("Content-Type", ""),
                "elapsed_ms": int((time.time() - t0) * 1000),
                "size": len(raw), "raw": raw}
    except urllib.error.URLError as e:
        return {"ok": False,
                "error": "could not reach API: %s"
                % getattr(e.reason, "strerror", e.reason),
                "kind": "unreachable",
                "elapsed_ms": int((time.time() - t0) * 1000), "size": 0}
    except (TimeoutError, socket.timeout):
        return {"ok": False, "error": "request timed out after %ds"
                % FETCH_TIMEOUT, "kind": "timeout",
                "elapsed_ms": int((time.time() - t0) * 1000), "size": 0}
    except Exception as e:
        return {"ok": False, "error": "fetch failed: %s" % e,
                "kind": "error",
                "elapsed_ms": int((time.time() - t0) * 1000), "size": 0}
    elapsed = int((time.time() - t0) * 1000)
    if len(raw) > MAX_BODY:
        return {"ok": False, "error": "response too large (>2 MB)",
                "kind": "oversize", "status": status,
                "elapsed_ms": elapsed, "size": len(raw)}
    return {"ok": True, "status": status, "content_type": ctype,
            "elapsed_ms": elapsed, "size": len(raw), "raw": raw}


def _nested_get(data, dotted):
    cur = data
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and cur and isinstance(cur[0], dict) \
                and part in cur[0]:
            cur = cur[0][part]
        else:
            return False
    return True


def _check_endpoint(ep, fetch, latency_ms):
    """Score one endpoint's fetch against its spec. Returns
    (checks list, diagnosis str)."""
    checks = []
    status = fetch.get("status")
    if fetch.get("kind") == "blocked":
        checks.append({"name": "reachable", "pass": False,
                       "detail": fetch["error"]})
        return checks, "Blocked by the SSRF guard: %s" % fetch["error"]
    if fetch.get("kind") in ("unreachable", "timeout", "error",
                             "oversize"):
        checks.append({"name": "reachable", "pass": False,
                       "detail": fetch["error"]})
        return checks, "Request failed: %s" % fetch["error"]
    checks.append({"name": "reachable", "pass": True,
                   "detail": "HTTP %s in %d ms" % (status,
                                                    fetch["elapsed_ms"])})
    checks.append({"name": "status == %d" % ep["expected_status"],
                   "pass": status == ep["expected_status"],
                   "detail": "got HTTP %s" % status})
    checks.append({"name": "latency <= %d ms" % latency_ms,
                   "pass": fetch["elapsed_ms"] <= latency_ms,
                   "detail": "%d ms" % fetch["elapsed_ms"]})
    ctype = (fetch.get("content_type") or "").lower()
    is_json = "json" in ctype
    text = fetch["raw"].decode("utf-8", "replace")
    data = None
    json_err = None
    if text.lstrip().startswith(("{", "[")):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            json_err = "invalid JSON: %s" % e
    if ep["expected_keys"]:
        if data is None:
            checks.append({"name": "valid JSON", "pass": False,
                           "detail": json_err or
                           "response is not JSON (content-type: %s)"
                           % (ctype or "none")})
            for k in ep["expected_keys"]:
                checks.append({"name": "key '%s' present" % k,
                               "pass": False,
                               "detail": "no JSON body to check"})
        else:
            checks.append({"name": "valid JSON", "pass": True,
                           "detail": "parsed OK"})
            for k in ep["expected_keys"]:
                ok = _nested_get(data, k)
                checks.append({"name": "key '%s' present" % k,
                               "pass": ok,
                               "detail": "found" if ok
                               else "missing from response"})
    else:
        checks.append({"name": "valid JSON", "pass": data is not None,
                       "detail": "parsed OK" if data is not None
                       else (json_err or "not JSON")})
    failing = [c for c in checks if not c["pass"]]
    if not failing:
        diag = ("All checks passed — HTTP %s in %d ms."
                % (status, fetch["elapsed_ms"]))
    else:
        diag = ("Failed: " + "; ".join(
            "%s (%s)" % (c["name"], c["detail"]) for c in failing))
    return checks, diag


# ---------------------------------------------------------------- suite
def generate(inp):
    """Build the result: suite spec + (optional) live run +
    score + flags. No LLM involved."""
    eps = inp["endpoints"]
    suite = []
    for ep in eps:
        checks = ["status == %d" % ep["expected_status"],
                  "latency <= %d ms" % inp["latency_ms"],
                  "valid JSON"]
        checks += ["key '%s' present" % k for k in ep["expected_keys"]]
        suite.append({
            "method": ep["method"], "path": ep["path"],
            "url": inp["base_url"] + ep["path"],
            "expected_status": ep["expected_status"],
            "expected_keys": list(ep["expected_keys"]),
            "body": ep["body"],
            "checks": checks,
        })

    run = None
    if inp["run_live"]:
        results = []
        for ep in eps:
            fetch = _fetch_one(inp["base_url"], ep, inp["auth"])
            checks, diag = _check_endpoint(ep, fetch, inp["latency_ms"])
            results.append({
                "method": ep["method"], "path": ep["path"],
                "expected_status": ep["expected_status"],
                "status": fetch.get("status"),
                "elapsed_ms": fetch.get("elapsed_ms", 0),
                "size": fetch.get("size", 0),
                "checks": checks,
                "passed": all(c["pass"] for c in checks),
                "diagnosis": diag,
                "snippet": (fetch.get("raw") or b"")[:300].decode(
                    "utf-8", "replace") if fetch.get("raw") else
                (fetch.get("error") or ""),
                "kind": fetch.get("kind"),
            })
        probe = None
        if inp["error_probe"]:
            probe_fetch = _fetch_one(
                inp["base_url"],
                {"method": "GET",
                 "path": "/__api_testing_agent_no_such_path__",
                 "body": None},
                inp["auth"])
            probe = {
                "status": probe_fetch.get("status"),
                "elapsed_ms": probe_fetch.get("elapsed_ms", 0),
                "kind": probe_fetch.get("kind"),
                "proper_404": probe_fetch.get("status") in (404, 405, 400),
                "detail": ("HTTP %s" % probe_fetch.get("status")
                           if probe_fetch.get("status") is not None
                           else probe_fetch.get("error") or "no response"),
            }
        run = {"results": results, "probe": probe}

    score, factors = _score(inp, run)
    flags = _flags(inp, run, score)
    summary = _summary(inp, run, score)
    return {
        "base_url": inp["base_url"],
        "auth_type": inp["auth"]["type"],
        "latency_ms": inp["latency_ms"],
        "suite": suite,
        "run": run,
        "ran_live": bool(run),
        "score": score,
        "factors": factors,
        "flags": flags,
        "summary": summary,
        "llm_used": False,
        "generated_code": generate_test_code(inp),
    }


def _score(inp, run):
    """0-100 health score with visible factors."""
    factors = []
    if not run:
        factors.append({"name": "suite generated (not run live)",
                        "weight": 100, "got": 0,
                        "detail": "Run it live to score this API — "
                        "the suite above is ready to execute."})
        return 0, factors
    results = run["results"]
    n = len(results)
    if n == 0:
        return 0, factors
    passed = sum(1 for r in results if r["passed"])
    factors.append({"name": "endpoints fully passing", "weight": 35,
                    "got": round(35 * passed / n),
                    "detail": "%d of %d endpoints pass every check"
                    % (passed, n)})
    status_ok = sum(1 for r in results
                    if r["status"] == r["expected_status"])
    factors.append({"name": "status codes match", "weight": 20,
                    "got": round(20 * status_ok / n),
                    "detail": "%d of %d returned the expected status"
                    % (status_ok, n)})
    fast = sum(1 for r in results
               if r["elapsed_ms"] <= inp["latency_ms"]
               and r["status"] is not None)
    factors.append({"name": "latency within budget", "weight": 15,
                    "got": round(15 * fast / n),
                    "detail": "%d of %d answered within %d ms"
                    % (fast, n, inp["latency_ms"])})
    keyed = [r for r in results
             if any(c["name"].startswith("key '") for c in r["checks"])]
    if keyed:
        key_ok = sum(1 for r in keyed
                     if all(c["pass"] for c in r["checks"]
                            if c["name"].startswith("key '")
                            or c["name"] == "valid JSON"))
        factors.append({"name": "schema / expected keys", "weight": 15,
                        "got": round(15 * key_ok / len(keyed)),
                        "detail": "%d of %d key-checked endpoints "
                        "have all expected keys" % (key_ok, len(keyed))})
    else:
        factors.append({"name": "schema / expected keys", "weight": 15,
                        "got": 8,
                        "detail": "no expected keys were listed — add "
                        "keys to check response shape (half marks)"})
    probe = run.get("probe")
    if probe is None:
        factors.append({"name": "error handling (404 probe)", "weight": 10,
                        "got": 5,
                        "detail": "error probe was off — turn it on to "
                        "verify 404 handling (half marks)"})
    elif probe.get("proper_404"):
        factors.append({"name": "error handling (404 probe)", "weight": 10,
                        "got": 10,
                        "detail": "unknown path correctly returns "
                        "HTTP %s" % probe["status"]})
    else:
        factors.append({"name": "error handling (404 probe)", "weight": 10,
                        "got": 0,
                        "detail": "unknown path returned %s — the API "
                        "does not 404 cleanly" % probe["detail"]})
    methods = {r["method"] for r in results}
    has_write = bool(methods & {"POST", "PUT", "PATCH", "DELETE"})
    if has_write and n >= 3:
        factors.append({"name": "coverage (read + write)", "weight": 5,
                        "got": 5,
                        "detail": "%d endpoints incl. write methods"
                        % n})
    elif has_write or n >= 3:
        factors.append({"name": "coverage (read + write)", "weight": 5,
                        "got": 3,
                        "detail": "add a write method or more endpoints "
                        "for fuller coverage"})
    else:
        factors.append({"name": "coverage (read + write)", "weight": 5,
                        "got": 1,
                        "detail": "only %d read-only endpoint(s) — add "
                        "write methods and more paths" % n})
    total = sum(f["got"] for f in factors)
    return min(100, max(0, total)), factors


def _flags(inp, run, score):
    flags = []
    eps = inp["endpoints"]
    seen = {}
    for ep in eps:
        key = (ep["method"], ep["path"])
        if key in seen:
            flags.append({"code": "duplicate_endpoint",
                          "message": "%s %s is listed twice — the "
                          "second copy adds no coverage"
                          % (ep["method"], ep["path"]),
                          "fix": "Remove the duplicate line."})
        seen[key] = True
    if not any(ep["method"] in ("POST", "PUT", "PATCH", "DELETE")
               for ep in eps):
        flags.append({"code": "no_write_methods",
                      "message": "No write endpoints (POST/PUT/PATCH/"
                      "DELETE) — reads only.",
                      "fix": "Add at least one write endpoint to test "
                      "creates/updates."})
    if not any(ep["expected_keys"] for ep in eps):
        flags.append({"code": "no_expected_keys",
                      "message": "No expected JSON keys listed — the "
                      "suite only checks status and latency.",
                      "fix": "Add key1,key2 after the status, e.g. "
                      "GET /users 200 id,name,email."})
    if not run:
        flags.append({"code": "not_run_live",
                      "message": "Suite generated but not run — no "
                      "live evidence yet.",
                      "fix": "Tick 'Run live now' and regenerate to "
                      "get a real pass/fail report."})
        return flags
    for r in run["results"]:
        if r.get("kind") == "blocked":
            flags.append({"code": "blocked_host",
                          "message": "%s %s was refused: %s"
                          % (r["method"], r["path"], r["snippet"]),
                          "fix": "Use a public API host — localhost "
                          "and private IPs are never fetched."})
        elif r.get("kind") == "unreachable":
            flags.append({"code": "base_unreachable",
                          "message": "%s %s unreachable: %s"
                          % (r["method"], r["path"], r["snippet"]),
                          "fix": "Check the base URL spelling, and "
                          "that the API is up (try it in a browser)."})
        elif r.get("kind") == "timeout":
            flags.append({"code": "request_timeout",
                          "message": "%s %s timed out after %ds"
                          % (r["method"], r["path"], FETCH_TIMEOUT),
                          "fix": "The endpoint is too slow or hung — "
                          "check server logs, then raise the latency "
                          "budget if the slowness is expected."})
        if r["status"] in (401, 403):
            flags.append({"code": "auth_failed",
                          "message": "%s %s returned HTTP %s — auth "
                          "rejected" % (r["method"], r["path"],
                                        r["status"]),
                          "fix": "Check the auth type and credentials "
                          "(bearer token / basic user+pass / API-key "
                          "header) — they are only used for this run."})
        if r["status"] and r["status"] >= 500:
            flags.append({"code": "server_error",
                          "message": "%s %s returned HTTP %s (server "
                          "error)" % (r["method"], r["path"],
                                      r["status"]),
                          "fix": "Server-side fault — check API logs "
                          "for this path before re-running."})
        if r["status"] is not None and \
                r["status"] != r["expected_status"] and \
                r["status"] not in (401, 403) and r["status"] < 500:
            flags.append({"code": "status_mismatch",
                          "message": "%s %s returned HTTP %s, expected "
                          "%s" % (r["method"], r["path"], r["status"],
                                  r["expected_status"]),
                          "fix": "Fix the API, or correct the expected "
                          "status in the endpoint line."})
        if r["status"] is not None and \
                r["elapsed_ms"] > inp["latency_ms"]:
            flags.append({"code": "slow_endpoint",
                          "message": "%s %s took %d ms (budget %d ms)"
                          % (r["method"], r["path"], r["elapsed_ms"],
                             inp["latency_ms"]),
                          "fix": "Profile the slow path (DB query, "
                          "cold start, pagination) or raise the "
                          "latency budget if it is acceptable."})
        for c in r["checks"]:
            if c["name"] == "valid JSON" and not c["pass"]:
                flags.append({"code": "non_json_response",
                              "message": "%s %s did not return valid "
                              "JSON: %s" % (r["method"], r["path"],
                                            c["detail"]),
                              "fix": "Set Content-Type: application/"
                              "json and return a JSON body."})
            if c["name"].startswith("key '") and not c["pass"]:
                flags.append({"code": "missing_key",
                              "message": "%s %s is missing expected key "
                              "%s" % (r["method"], r["path"],
                                      c["name"][5:-9]),
                              "fix": "Add the field to the response, or "
                              "remove it from the expected keys."})
    probe = run.get("probe")
    if probe and not probe.get("proper_404") and \
            probe.get("status") is not None:
        flags.append({"code": "error_probe_200",
                      "message": "Unknown path returned %s instead of "
                      "404 — clients cannot tell a bad path from a "
                      "real resource" % probe["detail"],
                      "fix": "Return 404 with a JSON error body for "
                      "unknown routes."})
    if score < 60:
        flags.append({"code": "low_health_score",
                      "message": "Health score %d/100 is below 60 — "
                      "fix the failing checks above first."
                      % score,
                      "fix": "Work through the flags in order: "
                      "reachability, status, then schema."})
    return flags


def _summary(inp, run, score):
    n = len(inp["endpoints"])
    if not run:
        return ("Generated a %d-endpoint test suite for %s. Run it "
                "live (or download test_api.py) to get a pass/fail "
                "report and a health score."
                % (n, inp["base_url"]))
    passed = sum(1 for r in run["results"] if r["passed"])
    grade = ("A" if score >= 90 else "B" if score >= 75 else
             "C" if score >= 60 else "D" if score >= 40 else "F")
    return ("Ran %d endpoint(s) against %s: %d passed, %d failed. "
            "API health %d/100 (grade %s)."
            % (n, inp["base_url"], passed, n - passed, score, grade))


def grade(score):
    return ("A" if score >= 90 else "B" if score >= 75 else
            "C" if score >= 60 else "D" if score >= 40 else "F")


# ---------------------------------------------------------------- generated code
def generate_test_code(inp):
    """Runnable stdlib-only test script for the suite. Auth via
    env vars — secrets are never baked in."""
    lines = [
        "#!/usr/bin/env python3",
        '"""Generated API test suite for %s.' % inp["base_url"],
        "Stdlib only — no pip installs. Run: python3 test_api.py",
        "",
        "Auth (set only if your API needs it):",
        "  API_TEST_TOKEN   Bearer token",
        "  API_TEST_USER / API_TEST_PASS   Basic auth",
        "  API_TEST_APIKEY  API-key header value",
        '"""',
        "import json",
        "import os",
        "import sys",
        "import time",
        "import urllib.error",
        "import urllib.request",
        "",
        'BASE_URL = os.environ.get("API_TEST_BASE_URL", "%s")'
        % inp["base_url"],
        "LATENCY_MS = int(os.environ.get(\"API_TEST_LATENCY_MS\", "
        '"%d"))' % inp["latency_ms"],
        "",
        "ENDPOINTS = [",
    ]
    for ep in inp["endpoints"]:
        body = (", \"body\": %s" % json.dumps(ep["body"])
                if ep["body"] is not None else "")
        lines.append(
            '    {"method": "%s", "path": "%s", "expected_status": %d,'
            ' "expected_keys": %s%s},'
            % (ep["method"], ep["path"], ep["expected_status"],
               json.dumps(ep["expected_keys"]), body))
    lines += [
        "]",
        "",
        "",
        "def _headers():",
        '    h = {"User-Agent": "api-testing-agent/1.0",',
        '         "Accept": "application/json"}',
        '    tok = os.environ.get("API_TEST_TOKEN")',
        "    if tok:",
        '        h["Authorization"] = "Bearer " + tok',
        '    user, pw = (os.environ.get("API_TEST_USER"),',
        '                os.environ.get("API_TEST_PASS"))',
        "    if user and pw:",
        "        import base64",
        '        raw = ("%s:%s" % (user, pw)).encode()',
        '        h["Authorization"] = "Basic " + base64.b64encode('
        'raw).decode()',
        '    key = os.environ.get("API_TEST_APIKEY")',
        "    if key:",
        '        h[os.environ.get("API_TEST_APIKEY_HEADER",',
        '          "X-API-Key")] = key',
        "    return h",
        "",
        "",
        "def _get(data, dotted):",
        "    cur = data",
        "    for part in dotted.split('.'):",
        "        if isinstance(cur, dict) and part in cur:",
        "            cur = cur[part]",
        "        elif isinstance(cur, list) and cur and \\",
        "                isinstance(cur[0], dict) and part in cur[0]:",
        "            cur = cur[0][part]",
        "        else:",
        "            return False",
        "    return True",
        "",
        "",
        "def main():",
        "    fails = 0",
        "    for ep in ENDPOINTS:",
        "        url = BASE_URL + ep['path']",
        "        data = None",
        "        headers = _headers()",
        "        if ep.get('body') is not None:",
        "            data = json.dumps(ep['body']).encode()",
        "            headers['Content-Type'] = 'application/json'",
        "        req = urllib.request.Request(url, data=data,",
        "                                     method=ep['method'],",
        "                                     headers=headers)",
        "        t0 = time.time()",
        "        problems = []",
        "        try:",
        "            with urllib.request.urlopen(req, timeout=15) as r:",
        "                raw = r.read()",
        "                status = r.status",
        "        except urllib.error.HTTPError as e:",
        "            raw, status = e.read(), e.code",
        "        except Exception as e:",
        "            print('FAIL %s %s: %s' % (ep['method'], ep['path'], e))",
        "            fails += 1",
        "            continue",
        "        ms = int((time.time() - t0) * 1000)",
        "        if status != ep['expected_status']:",
        "            problems.append('status %s != %s' % (status,",
        "                            ep['expected_status']))",
        "        if ms > LATENCY_MS:",
        "            problems.append('slow: %d ms > %d ms' % (ms, LATENCY_MS))",
        "        parsed = None",
        "        try:",
        "            parsed = json.loads(raw.decode('utf-8'))",
        "        except Exception:",
        "            problems.append('response is not valid JSON')",
        "        if parsed is not None:",
        "            for k in ep['expected_keys']:",
        "                if not _get(parsed, k):",
        "                    problems.append('missing key %r' % k)",
        "        if problems:",
        "            print('FAIL %s %s (%d ms): %s' % (ep['method'],",
        "                  ep['path'], ms, '; '.join(problems)))",
        "            fails += 1",
        "        else:",
        "            print('PASS %s %s (%d ms)' % (ep['method'],",
        "                  ep['path'], ms))",
        "    print('%d/%d endpoints passed' % (len(ENDPOINTS) - fails,",
        "                                      len(ENDPOINTS)))",
        "    return 1 if fails else 0",
        "",
        "",
        "if __name__ == '__main__':",
        "    sys.exit(main())",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- polish validation
def validate_polish(reply, result, inp):
    """Strictly validate an LLM polish of the summary + the
    per-endpoint diagnoses. Returns (new_result, units_used).
    A bad unit falls back silently to its rule text."""
    if not isinstance(result, dict) or "run" not in result:
        return result, 0
    run = result.get("run")
    if not run:
        return result, 0
    originals = [result.get("summary", "")] + \
        [r.get("diagnosis", "") for r in run["results"]]
    try:
        data = json.loads(reply)
        if isinstance(data, dict) and "causes" in data:
            data = data["causes"]
        if isinstance(data, dict):
            new_units = [data.get("summary", "")] + list(
                data.get("diagnoses") or [])
        elif isinstance(data, list):
            new_units = [str(x) for x in data]
        else:
            return result, 0
    except (json.JSONDecodeError, TypeError, AttributeError):
        # fenced or double-encoded JSON: try to extract the object
        m = re.search(r"\{.*\}", reply, re.S)
        if not m:
            return result, 0
        try:
            data = json.loads(m.group(0))
            if not isinstance(data, dict):
                return result, 0
            new_units = [data.get("summary", "")] + list(
                data.get("diagnoses") or [])
        except (json.JSONDecodeError, TypeError):
            return result, 0
    if len(new_units) != len(originals):
        return result, 0
    used = 0
    out = json.loads(json.dumps(result))  # deep copy
    for i, (old, new) in enumerate(zip(originals, new_units)):
        if not _unit_ok(old, new):
            continue
        if i == 0:
            out["summary"] = new
        else:
            out["run"]["results"][i - 1]["diagnosis"] = new
        used += 1
    if used:
        out["llm_used"] = True
    return out, used


def _unit_ok(old, new):
    if not isinstance(new, str):
        return False
    new = new.strip()
    if len(new) < 10 or len(new) > 2000:
        return False
    if len(new) > max(60, len(old) * 4):
        return False
    # numbers must be retained (Counter-based, multiset compare)
    if Counter(_NUMBER_RE.findall(old)) != \
            Counter(_NUMBER_RE.findall(new)):
        return False
    # no new URLs / emails
    if set(_URL_RE.findall(new)) - set(_URL_RE.findall(old)):
        return False
    if set(_EMAIL_RE.findall(new)) - set(_EMAIL_RE.findall(old)):
        return False
    # no echo of the original
    if difflib.SequenceMatcher(None, old.lower(),
                               new.lower()).ratio() >= 0.90:
        return False
    # no prompt leak
    low = new.lower()
    if any(w in low for w in _PROMPT_LEAK_WORDS):
        return False
    # no AI tells (word-boundary regex — "Furthermore," counts)
    if any(r.search(new) for r in _AI_TELL_RES):
        return False
    return True


# ---------------------------------------------------------------- export
def export_text(result, fmt):
    """md / txt report for a stored result."""
    if fmt not in ("md", "txt"):
        raise ValueError("unknown format")
    score = result.get("score", 0)
    lines = []
    if fmt == "md":
        lines.append("# API Test Report — %s" % result.get("base_url", ""))
        lines.append("")
        lines.append("**Health: %d/100 (grade %s)** — %s"
                     % (score, grade(score), result.get("summary", "")))
        lines.append("")
        lines.append("## Score factors")
        for f in result.get("factors", []):
            lines.append("- %s: %d/%d — %s"
                         % (f["name"], f["got"], f["weight"], f["detail"]))
        lines.append("")
        lines.append("## Endpoints")
        run = result.get("run")
        if run:
            for r in run["results"]:
                mark = "PASS" if r["passed"] else "FAIL"
                lines.append("- [%s] %s %s — HTTP %s in %d ms — %s"
                             % (mark, r["method"], r["path"],
                                r["status"], r["elapsed_ms"],
                                r["diagnosis"]))
            if run.get("probe"):
                p = run["probe"]
                lines.append("- Error probe (unknown path): %s"
                             % p["detail"])
        else:
            for s in result.get("suite", []):
                lines.append("- %s %s (expect %s)"
                             % (s["method"], s["path"],
                                s["expected_status"]))
        lines.append("")
        lines.append("## Flags")
        for fl in result.get("flags", []):
            lines.append("- %s — fix: %s" % (fl["message"], fl["fix"]))
        if not result.get("flags"):
            lines.append("- None.")
    else:
        lines.append("API TEST REPORT — %s" % result.get("base_url", ""))
        lines.append("Health: %d/100 (grade %s)"
                     % (score, grade(score)))
        lines.append(result.get("summary", ""))
        lines.append("")
        lines.append("SCORE FACTORS")
        for f in result.get("factors", []):
            lines.append("  %s: %d/%d — %s"
                         % (f["name"], f["got"], f["weight"], f["detail"]))
        lines.append("")
        lines.append("ENDPOINTS")
        run = result.get("run")
        if run:
            for r in run["results"]:
                mark = "PASS" if r["passed"] else "FAIL"
                lines.append("  [%s] %s %s — HTTP %s in %d ms — %s"
                             % (mark, r["method"], r["path"],
                                r["status"], r["elapsed_ms"],
                                r["diagnosis"]))
        else:
            for s in result.get("suite", []):
                lines.append("  %s %s (expect %s)"
                             % (s["method"], s["path"],
                                s["expected_status"]))
        lines.append("")
        lines.append("FLAGS")
        for fl in result.get("flags", []):
            lines.append("  - %s — fix: %s" % (fl["message"], fl["fix"]))
        if not result.get("flags"):
            lines.append("  None.")
    return "\n".join(lines) + "\n"
