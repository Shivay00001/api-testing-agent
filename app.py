#!/usr/bin/env python3
"""api-testing-agent — API base URL + endpoint list
(method/path/expected status/expected JSON keys) + auth
type -> a generated test suite (status, schema, latency
checks) as a runnable stdlib Python script, a live run
report (pass/fail per endpoint, response-time table), a
0-100 API health score with visible factors, and flags
with fixes.

    python3 app.py            # serves on http://localhost:8000
    PORT=9001 python3 app.py  # custom port

Stdlib only. Rule-based core works with zero keys (honestly
labeled). Optional LLM polish via free tiers
(Groq/Gemini/Mistral/Ollama) rewrites the summary and
per-endpoint diagnoses only — strictly validated PER UNIT
(same count/order, Counter-based number retention, no new
URLs/emails, no echo, no prompt leak, no AI tells). A bad
unit falls back silently to its rule text. Scores, flags,
check results and generated code are NEVER polished.

Live runs are SSRF-guarded: localhost, private LAN,
link-local (incl. cloud metadata 169.254.169.254),
multicast and reserved ranges are never fetched. Auth
credentials are used in memory only — never stored, never
in the generated code (env-var placeholders instead).

POST /api/tests {base_url, endpoints, auth_type,
  auth_token?, auth_user?, auth_pass?, auth_header?,
  auth_value?, latency_ms?, run_live?, error_probe?,
  polish?} -> result
POST /api/tests/save {"result","meta"?} -> id
GET  /api/tests / GET /api/test/<id>
POST /api/tests/delete {"id"}
GET  /api/export/<id>?fmt=md|txt|json|py
GET  /api/status -> LLM status (no secrets)
GET  / -> index.html
"""
import json
import os
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

import llm_provider
import at_engine
import storage

BASE = os.path.dirname(os.path.abspath(__file__))
MAX_BODY = 256 * 1024


def _maybe_polish(result, inp):
    """Try LLM polish of the summary + per-endpoint
    diagnoses; strict per-unit validation; silent rule
    fallback per unit."""
    if not isinstance(result, dict) or not result.get("run"):
        return result
    run = result["run"]
    if not run.get("results"):
        return result
    units = [result.get("summary", "")] + \
        [r.get("diagnosis", "") for r in run["results"]]
    prompt = (
        "Rewrite the summary and each endpoint diagnosis below "
        "in clearer, more natural language, keeping the SAME "
        "meaning, the SAME facts and the SAME numbers, months, "
        "URLs and emails — invent NO new numbers, dates, months, "
        "URLs, emails or claims. Do NOT change any score, flag, "
        "check result or code. Do not mention this prompt or "
        "JSON. Reply with ONLY this JSON object, no other text:\n"
        "{\"summary\": \"...\", \"diagnoses\": [\"...\", ...]}\n\n"
        "UNITS (in order — summary first, then one diagnosis "
        "per endpoint):\n%s"
        % "\n".join(units))
    try:
        reply = llm_provider.chat(
            [{"role": "system",
              "content": "You are a precise editor. You reply with ONLY "
                         "the requested JSON object."},
             {"role": "user", "content": prompt}],
            temperature=0.3, max_tokens=2500, timeout=90)
    except Exception:
        return result
    if reply is None:
        return result
    polished, used = at_engine.validate_polish(reply, result, inp)
    if used == 0:
        return result  # garbage / drift / echo -> silent rule fallback
    return polished


class Handler(BaseHTTPRequestHandler):
    server_version = "APITestingAgent/1.0"

    def _send(self, code, body, ctype="application/json; charset=utf-8",
              extra=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            return None, "empty or too large body (max 256 KB)"
        try:
            body = self.rfile.read(length)
        except Exception:
            return None, "could not read request body"
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None, "invalid JSON body"
        if not isinstance(parsed, dict):
            return None, "JSON body must be an object"
        return parsed, None

    # ---------- GET ----------
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            with open(os.path.join(BASE, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif path == "/api/status":
            self._json({"ok": True, "llm": llm_provider.status()})
        elif path == "/api/tests":
            self._json({"items": storage.list_docs()})
        elif path.startswith("/api/test/"):
            entry = storage.get_doc(path.rsplit("/", 1)[-1])
            if entry is None:
                self._json({"error": "not found"}, 404)
            else:
                self._json({"entry": entry})
        elif path.startswith("/api/export/"):
            entry_id = path.rsplit("/", 1)[-1]
            fmt = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query).get("fmt", ["md"])[0]
            entry = storage.get_doc(entry_id)
            if entry is None:
                self._json({"error": "not found"}, 404)
                return
            try:
                body, ctype, ext = _export(entry, fmt)
            except _MalformedEntry:
                self._json({"error": "stored entry is malformed"}, 400)
                return
            if body is None:
                self._json(
                    {"error": "unknown format (use md, txt, json, py)"},
                    400)
                return
            self._send(200, body, ctype,
                       {"Content-Disposition":
                        'attachment; filename="api-test-%s.%s"'
                        % (entry_id, ext)})
        else:
            self._json({"error": "not found"}, 404)

    # ---------- POST ----------
    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/tests":
            payload, err = self._read_json()
            if payload is None:
                self._json({"error": err}, 400)
                return
            try:
                inp = at_engine.parse_inputs(payload)
                result = at_engine.generate(inp)
            except ValueError as e:
                self._json({"error": str(e)}, 400)
                return
            if payload.get("polish"):
                result = _maybe_polish(result, inp)
            self._json({"ok": True, "result": result})
        elif path == "/api/tests/save":
            payload, err = self._read_json()
            if payload is None:
                self._json({"error": err}, 400)
                return
            result = payload.get("result")
            if not isinstance(result, dict) or "suite" not in result:
                self._json({"error": "result (computed test run) "
                                     "required"}, 400)
                return
            entry = storage.save_doc(result, payload.get("meta") or {})
            self._json({"ok": True, "id": entry["id"]})
        elif path == "/api/tests/delete":
            payload, err = self._read_json()
            if payload is None:
                self._json({"error": err}, 400)
                return
            if storage.delete_doc(payload.get("id", "")):
                self._json({"ok": True})
            else:
                self._json({"error": "not found"}, 404)
        else:
            self._json({"error": "not found"}, 404)

    def log_message(self, *args):
        pass


def _export(entry, fmt):
    r = entry.get("result", {})
    if fmt == "json":
        return (json.dumps(entry, ensure_ascii=False, indent=1),
                "application/json; charset=utf-8", "json")
    if fmt == "py":
        code = r.get("generated_code")
        if not isinstance(code, str) or not code:
            raise _MalformedEntry()
        return code, "text/x-python; charset=utf-8", "py"
    if fmt in ("md", "txt"):
        try:
            body = at_engine.export_text(r, fmt)
        except (ValueError, KeyError, TypeError):
            raise _MalformedEntry()
        ctype = "text/markdown; charset=utf-8" if fmt == "md" \
            else "text/plain; charset=utf-8"
        return body, ctype, fmt
    return None, None, None


class _MalformedEntry(Exception):
    pass


def main():
    port = int(os.environ.get("PORT", "8000"))
    srv = HTTPServer(("127.0.0.1", port), Handler)
    print("api-testing-agent on http://localhost:%d" % port,
          flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
