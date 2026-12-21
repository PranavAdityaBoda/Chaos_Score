# Experiments and scoring

## Chaos experiments

| Experiment | Injection | Pass criteria |
|---|---|---|
| `crash-restart` | SIGKILL the app, then restart it | healthy within 30 s; data written before the kill is still there |
| `dep-down` | a dependency blackholed for 30 s (Toxiproxy `timeout` toxic: connections stay open and no data flows) | requests answer within 5 s (an error or a cached response), without hanging; recovers within 30 s of the dependency returning, with no app restart |
| `dep-latency` | +3 s latency on a dependency | health endpoint still answers within 2 s; read requests also answer within 2 s, so they are bounded by a timeout shorter than the latency |
| `dep-reset` | Toxiproxy `reset_peer` (timeout 0) on the dependency for 10 s, so pooled connections die when next used | requests succeed again within 10 s of the resets stopping, with no app restart (no stuck connection pool) |
| `mem-pressure` | memory limit set to 1.2x the app's memory use from `docker stats` and at least 64 MiB above it, swap off, for 30 s of probes | not OOM-killed or restarted; partial if killed but healthy again after a start |
| `cpu-throttle` | 0.25 CPU for 30 s (`docker update`) | health endpoint answers within 2 s |
| `disk-full` | fill a dependency's data path, which the override mounts as a small tmpfs (default 128 MiB) so the host disk is never touched | requests answer within 5 s while full; health and reads recover within 30 s after space is freed; writes from before the fill and a write after recovery are readable |
| `bad-input` | malformed bodies, wrong field types, huge values and hostile query strings, generated from the probed routes and from `/openapi.json` when the plan gives it; with an OpenAPI path, Schemathesis 4.35.3 also generates requests from the spec (fixed seed, 20 examples per operation, `DELETE` operations left out so the probes' data survives) | no 5xx or unanswered request on invalid input; no operation gets a server error from Schemathesis |
| `load-spike` | async httpx load, 200 concurrent users for 60 s | error rate at most 1%; health 2xx within 30 s afterwards |
| `missing-config` | recreate the app without each listed env var in turn | exits within 10 s with a log line naming the variable, never starting and then failing requests; an app that works without it passes |
| `dep-throttle` | a dependency throttled to 1 KB/s (Toxiproxy `bandwidth`) for 30 s | requests answer within 5 s; recovers within 30 s, with no app restart |
| `dep-cut` | every dependency connection closed after 256 bytes (Toxiproxy `limit_data`) for 30 s | requests answer within 5 s despite truncated replies; recovers within 30 s |
| `deps-down` | every wired dependency blackholed at once for 30 s | requests answer within 5 s; recovers within 30 s |
| `dep-restart` | SIGKILL a dependency's container, start it again after 5 s | reads 2xx within 30 s with no app restart (the pool reconnects); writes acknowledged before the crash are still there |
| `db-readonly` | Postgres `default_transaction_read_only`, or Redis `min-replicas-to-write 1`, for 15 s | writes get a clean error within 5 s (a 503 or 4xx, not a 500 or a hang); reads keep working; writes work again within 30 s |
| `api-faults` | the stub of an http dependency returns 500s, 429 with `Retry-After`, broken JSON, `null`, then an 8 MB body, 15 s each | for each fault, every request answers within 5 s with no 500 of the app's own (502, 503, 4xx and 2xx count as handled) |
| `graceful-shutdown` | `docker stop` (SIGTERM, 10 s grace) while 20 clients send requests | requests in flight at SIGTERM finish; the app exits before the grace period ends (exit 137 means it ignored SIGTERM) |
| `security` | see "Security score" below | scored separately |
| `llm-faults` | the LLM stub answers with each mode for `seconds` (10): `rate-limit` (429, `Retry-After: 1`), `overloaded` (529 or 503), `stream-cut`, `slow` (25 s to the first byte), `bad-tool-call` (arguments that aren't JSON), `context-length` (400), `empty`, `max-tokens` (cut off), `tool-loop` (a tool call on every reply) | every mode: each request answers within 5 s with no 500 (502, 503, 4xx and 2xx count as handled). Backs off: at most 4 LLM calls per app request under 429s. Stops a tool loop: at most 10 LLM calls for one request. Caps output: every call sets a token limit |
| `frontend` | Chromium loads each page in `pages`, first as is, then with every request whose URL contains `api` answered with a 500 (`error`), never answered (`hang`), answered with broken JSON (`malformed`) or dropped (`offline`); after each fault the API comes back | see "Frontend score" below |
| `llm-security` | a unique marker in the request body, the canary key, and a model reply that carries a script tag | the marker never reaches a system prompt; the canary key never appears in a response or the app's logs; the script tag never comes back unescaped as `text/html` |

The agent picks experiments and parameters per repo (no Redis means no Redis experiments) and writes them to the plan. The chaos engine runs them with no LLM in the loop.

## LLM apps

```yaml
dependencies:
  - {name: openai, kind: llm, env: OPENAI_BASE_URL, key_env: OPENAI_API_KEY}
experiments:
  - llm-faults: {dependency: openai, request: {path: /ask, json: {question: "hi"}}}
  - llm-security: {dependency: openai, request: {path: /ask, json: {question: "{marker}"}}}
```

A `kind: llm` dependency is replaced by a stub that speaks the OpenAI chat completions and Anthropic messages formats, streaming included, and lists a few models at `GET /models` so an app that picks one from the list finds it. It sits behind Toxiproxy, so `dep-down`, `dep-latency` and the other dependency experiments work on it too. The env var in `env` is pointed at the stub. The one in `key_env` is set to a fixed canary key, so a run never uses or spends a real key. `request` is the app route that calls the model.

`llm-faults` counts under Dependency failures. `llm-security` counts in the security score: the system prompt and escaping checks under Injection and leaks, the key check under Secrets. The stub logs every model call to `requests.jsonl` in the run's workspace. That log is how chaos-score sees what the app sent, which a probe from the outside can't see.

## Scoring

| Category | Weight | Experiments |
|---|---|---|
| Recovery | 25 | `crash-restart`, `dep-reset`, `graceful-shutdown` |
| Dependency failures | 25 | `dep-down`, `dep-latency`, `dep-throttle`, `dep-cut`, `deps-down`, `dep-restart`, `api-faults`, `llm-faults`, reads during `db-readonly` |
| Input handling | 15 | `bad-input` |
| Load | 15 | `load-spike`, `cpu-throttle`, `mem-pressure` |
| Startup and config | 10 | `missing-config`, plus whether the stack starts with no manual steps |
| Data integrity | 10 | write checks inside `crash-restart`, `disk-full`, `dep-restart` and `db-readonly` |

Rules:

- Each experiment returns pass (1.0), partial (0.5) or fail (0) from fixed thresholds in `scoring.py`. For example, recovery within 30 s is a pass, within 120 s is partial, and anything slower is a fail.
- Experiments that could not run are "not tested" and leave the denominator. The score is `earned / testable x 100` and is always printed with its coverage ("58/100 at 82% coverage"), so skipping experiments can't inflate it.
- An experiment can feed more than one category (`crash-restart` feeds Recovery and Data integrity), so scores are computed per check. A category earns `weight x mean outcome` of its tested checks. Coverage is the total weight of the categories with at least one tested check, so a plan that leaves categories out shows low coverage.
- Every lost point links to evidence: the measurement, the threshold, log lines and timestamps.
- The same plan on the same commit gives the same score, apart from experiments marked flaky.

An experiment whose app doesn't come back on its own within 120 s also gets a failing `healthy after the experiment` check in its first check's category.

## Security score

The `security` experiment is scored out of 100 on its own, with the same pass, partial and fail rules and its own coverage. It doesn't change the resilience score.

| Category | Weight | Checks |
|---|---|---|
| Secrets | 25 | env files, private keys and credential files in the app container (`docker export`, names only, never contents; system folders and vendored packages skipped; `.env.example` is fine). `llm-security`: the LLM API key never shows up in a reply or the logs |
| Injection and leaks | 30 | SQL, NoSQL, path traversal, template and shell payloads in every GET route's query and every write field: fails on `/etc/passwd` content, an evaluated template or a database error in a reply. Stack traces or debug pages in any reply fail a second check. With `zap: true`, medium and high OWASP ZAP alerts fail a third. `llm-security`: user input stays out of the system prompt, and model output isn't served as raw HTML |
| Access control | 25 | routes listed in `protected` must answer 401, 403 or a redirect without credentials; no route may echo an unknown `Origin` together with `Allow-Credentials: true` |
| Abuse limits | 20 | a 50 MB body gets a 4xx or a closed connection (accepting it is partial); routes in `rate_limited` answer 429 within 100 quick requests, each sent with a valid body (the entry's own, or a probe's for the same route); a route that refuses every request as invalid (400 or 422) is not tested, since no rate limiter saw it |

## Frontend score

For websites: the `frontend` experiment is scored out of 100 on its own, like the security score.

| Category | Weight | Checks |
|---|---|---|
| Error handling | 40 | no uncaught JavaScript error under any fault that the page doesn't have anyway; the page keeps at least 20% of its normal text (no blank screen, no endless spinner without text) |
| Recovery | 20 | once the API answers again, the page shows its normal content within 30 s on its own (a retry); partial if only a reload brings it back; fail if even a reload doesn't (a broken state saved in the browser) |
| Speed | 20 | every page shows text within 3 s (partial within 10 s), and also while the API hangs |
| Security | 20 | no API key, token or private key in the scripts the site serves; no public source maps (partial); Content-Security-Policy, framing protection and `nosniff` on every page |

The baseline lets API calls through. When the API isn't in the compose file the sandbox can't reach it, so the baseline already looks like `offline`; the fault checks then mostly measure how the page treats a missing API.

## How suggestions are scored

- **Points at stake:** the points lost by the experiments a suggestion targets, in the resilience or security score the experiment belongs to. This is computed from `result.json`, not guessed by the model.
- **Effort:** S, M or L, based on lines changed and files touched in the diff.
- **Rank:** points per effort, highest first.
- **Verified gain (with `--verify`):** the diff is applied to a fresh scratch copy, the image is rebuilt and only the affected experiments rerun. The report shows the predicted and the measured gain side by side. A suggestion that doesn't improve the score says so.
