# Plan file and output

Written by `plan` or by the skill, read by `exec`. You can edit it by hand.

```yaml
repo: ephemeris
compose: docker-compose.yml          # or a Dockerfile
app: web
port: 8000                           # the app's container port
health: /health
probes:
  read: [/api/planets, /api/apod]
  write: []
dependencies:
  - name: nasa-api
    kind: http
    env: NASA_BASE_URL
experiments:
  - crash-restart
  - dep-down: {dependency: nasa-api, seconds: 30}
  - dep-latency: {dependency: nasa-api, ms: 3000}
  - bad-input: {openapi: /openapi.json}
  - load-spike: {users: 200, seconds: 60}
  - missing-config: {env: [NASA_API_KEY]}
  - cpu-throttle: {cpus: 0.25}
  - mem-pressure: {factor: 1.2}
```

Other fields:

- A dependency that isn't `kind: http` also needs `service` (its compose service) and `port` (its container port), for example `{name: redis, kind: redis, env: REDIS_URL, service: redis, port: 6379}`. Leave `env` out when the app has no env var for it; alias wiring routes it instead.
- A `kind: http` dependency needs `env` and can list canned answers: `responses: [{path: /planetary/apod, status: 200, json: {title: "test"}}]`. Paths match exactly, ignoring the query string.
- `{name: nasa, kind: external, host: api.nasa.gov}` (and `port`, default 443) is a host the code calls directly. Its experiments go through a proxy that answers to that name and makes real calls to the host.
- `{name: openai, kind: llm, env: OPENAI_BASE_URL, key_env: OPENAI_API_KEY}` is a model API (OpenAI or Anthropic format), answered by the stub. `key_env` is optional; the override sets it to a canary key.
- `record: https://api.example.com/v1` on a `kind: http` dependency records the real API's JSON answers for replay (see [Docker setup](architecture.md#docker-setup)). It is the URL the env var normally holds.
- A write probe is `{path: /notes, json: {text: "{marker}"}, check: /notes}`, with `method: PUT` or `PATCH` when the route isn't a POST. The harness replaces `{marker}` with a unique string, sends the body, and after a crash checks that the `check` route's response still contains the marker. With no write probes, Data integrity is not tested. A probe can send `form: {text: "{marker}"}` instead of `json`, form-encoded, for a route that handles an HTML form.
- A read probe can also be a request with a body, `{path: /, form: {vote: a}}` (`json` and `method` work as for writes). Use one when the only route that touches a dependency is a POST, such as a form handler: the dependency experiments, recovery checks and load test then send that request wherever they would GET a read path, and bad input and the injection checks send it bad fields. Results list it as `POST /`.
- `probes: {headers: {X-API-Key: dev-key}}` sends those headers on every request to the app (probes, load, bad input, Schemathesis), except the anonymous requests that check `protected` routes. Use it for an app that wants a key on every route; the key should be a dev one, since the plan file stores it.
- Parameters and defaults:
  - `dep-down`: `dependency`, `seconds` (30)
  - `dep-latency`: `dependency`, `ms` (3000), `seconds` (30)
  - `dep-reset`: `dependency`, `seconds` (10)
  - `cpu-throttle`: `cpus` (0.25), `seconds` (30)
  - `mem-pressure`: `factor` (1.2), `seconds` (30)
  - `disk-full`: `service`, `path`, `mb` (128), `seconds` (10). The path is a tmpfs for the whole run, so the service starts with an empty disk there and any restart wipes it. A plan with `disk-full` on the app's service, or on a service `dep-restart` restarts, is refused
  - `bad-input`: `openapi` (optional path)
  - `load-spike`: `users` (200), `seconds` (60)
  - `missing-config`: `env` (a list of names)
  - `dep-throttle`: `dependency`, `kbps` (1), `seconds` (30)
  - `dep-cut`: `dependency`, `bytes` (256), `seconds` (30)
  - `deps-down`: `seconds` (30)
  - `dep-restart`: `dependency` (one with a compose service), `seconds` down (5)
  - `db-readonly`: `dependency` (postgres or redis), `seconds` (15); needs write probes
  - `api-faults`: `dependency` (an http one), `modes` (all of `error`, `rate-limit`, `malformed`, `wrong-shape`, `huge`), `seconds` per mode (15)
  - `graceful-shutdown`: `users` (20), `grace` (10)
  - `security`: `openapi` (optional path), `protected` (GET routes that need a login), `rate_limited` (`POST /login`, `/search`, or `{path: /login, form: {user: a, password: b}}` to send a valid body), `zap` (false; needs `openapi`, adds about 10 minutes)
  - `llm-faults`: `dependency` (an llm one), `request` (`{path, method (POST), json}`, the route that calls the model), `modes` (all of `rate-limit`, `overloaded`, `stream-cut`, `slow`, `bad-tool-call`, `context-length`, `empty`, `max-tokens`), `seconds` per mode (10)
  - `llm-security`: `dependency` (an llm one), `request` (put `{marker}` in the field that carries the user's text)
  - `frontend`: `pages` (`[/]`), `api` (the part of a URL that marks the site's API calls, such as `/api/` or `https://api.example.com`; without it only speed and security are checked), `modes` (all of `error`, `hang`, `malformed`, `offline`)
- A website plan: the app service serves the built site (the repo's Dockerfile, or `Dockerfile.chaos` with nginx), `port` is its container port, `health` is `/`, and the experiments are `frontend`, plus `crash-restart` and `load-spike` if the site has a server worth testing.
- `compose: Dockerfile.chaos` points at a Dockerfile the agent wrote into the workspace for a repo with no Docker setup.

## Output files

Each run lives in `~/.cache/chaos-score/runs/<name>-<timestamp>/`:

```
workspace/          copy of the repo plus generated override files
chaos-plan.yaml     the plan that ran
result.json         every measurement, pass/partial/fail, score, coverage, points at stake
                    per experiment, the security score (`security`, when the plan probes it),
                    and the suggestions (rank, targets, points, effort, verified)
chaos-report.md     score, evidence, ranked suggestions with diffs, timeline
                    (values after api_key=, token=, password= and Bearer in log lines
                    are masked in result.json and the report)
trace.jsonl         every model call, tool call and chaos action (`export-trace` sends it as spans)
state.json          checkpoint for resume
suggestions/        one .diff per suggestion, in rank order
```

`verify` writes its rerun to a sibling directory, `<name>-<timestamp>-verify-<n>/`, with a `verify.json` holding the predicted and measured gain. When the patch is one of the run's suggestions, the result is also recorded on that suggestion in the original `result.json` and report.
