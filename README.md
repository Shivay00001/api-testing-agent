# API Testing Agent — test any REST API, free

Paste an API base URL + endpoint list → get a runnable
test suite, a live pass/fail run report, and a 0–100 API
health score. Free, no signup, no credit card. Stdlib-only
Python, runs anywhere.

## What it does

- **Endpoint list in, test suite out.** One line per
  endpoint: `METHOD /path [expected status] [expected JSON
  keys]` — e.g. `GET /users 200 id,name,email`. POST/PUT/
  PATCH bodies go after `|` as JSON. Nested keys work
  (`address.city`), and keys inside array items too.
- **Generated test script.** Every run produces a runnable
  stdlib-only `test_api.py` (status, schema, latency checks
  per endpoint, exit code 1 on failure) — copy it or
  download it, run `python3 test_api.py` anywhere. Auth
  comes from env vars (`API_TEST_TOKEN`, `API_TEST_USER` /
  `API_TEST_PASS`, `API_TEST_APIKEY`), never baked in.
- **Live run report.** Tick "Run live now" and the server
  actually hits your API: pass/fail per endpoint, HTTP
  status vs expected, response-time table, plus an error
  probe — a bogus path is requested to verify the API
  returns a clean 404 instead of a 200.
- **0–100 API health score** with 6 visible factors
  (endpoints passing, status match, latency, schema/keys,
  error handling, coverage) and a grade (A–F).
- **Flags with fixes** — unreachable base, SSRF-blocked
  host, status mismatch, slow endpoint, non-JSON response,
  missing key, auth rejected (401/403), server error (5xx),
  no clean 404, duplicate endpoint, reads-only suite.
- **Auth.** None, Bearer token, Basic, or API-key header —
  used in memory for the run only, never stored, never in
  the generated code.
- **Save / reopen / delete** runs, **.md / .txt / .json /
  test_api.py** export.
- **SSRF-guarded.** Localhost, private LAN, link-local
  (incl. cloud metadata 169.254.169.254), multicast and
  reserved ranges are never fetched.

## Run it

```bash
python3 app.py            # http://localhost:8000
PORT=9001 python3 app.py  # custom port
```

Then try the demo API (button fills it in):

```
https://jsonplaceholder.typicode.com
GET /users 200 id,name,email
GET /users/1 200 id,name
GET /posts/1 200 userId,id,title,body
POST /posts 201 title,body,userId | {"title":"foo","body":"bar","userId":1}
```

## Free-LLM polish (optional)

Rule-based core works with zero keys. To polish the
summary + per-endpoint diagnoses with a free model:

```bash
LLM_PROVIDER=groq LLM_MODEL=llama-3.3-70b-versatile \
  LLM_API_KEY=<free key, no card> python3 app.py
```

Providers: `groq` | `gemini` | `mistral` | `openrouter` |
`ollama` (local, no key). See
`~/workspace/research/2026-09-28-free-llm-api-landscape.md`
for current free models and signup links. Polish is
strictly validated per unit — same count/order,
numbers/months/URLs/emails retained, no echo, no prompt
leak, no AI tells. A bad unit falls back silently to its
rule text. Scores, flags, check results and generated code
are NEVER polished.

## API

```
POST /api/tests {base_url, endpoints, auth_type,
  auth_token?, auth_user?, auth_pass?, auth_header?,
  auth_value?, latency_ms?, run_live?, error_probe?,
  polish?} -> result
POST /api/tests/save {"result","meta"?} -> id
GET  /api/tests / GET /api/test/<id>
POST /api/tests/delete {"id"}
GET  /api/export/<id>?fmt=md|txt|json|py
GET  /api/status
GET  / -> index.html
```

## Tests

```bash
python3 test_sim.py    # 67 offline engine tests
python3 test_live.py   # 33 live-server tests (boots the app,
                       # runs against jsonplaceholder.typicode.com)
```

## Files

```
app.py            stdlib HTTP server + API routes
at_engine.py      parse / suite / live run / score / flags /
                  generated code / polish validation / export
storage.py        local JSON storage (data/tests.json)
index.html        UI (form, results, saved runs, export)
llm_provider.py   shared free-LLM provider (env-configured)
test_sim.py       offline engine tests
test_live.py      live-server tests
README.md         this file
```
