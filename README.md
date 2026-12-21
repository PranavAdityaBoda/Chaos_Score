# chaos-score

An AI agent harness for chaos engineering. An LLM agent reads the repo, plans the experiments, debugs the build and proposes fixes. The harness around it supplies an allowlist of tools, budgets, checkpoints, a trace, evals and a scoring engine the model can't touch. The agent does the judgment work, and deterministic code does the measuring.

Point chaos-score at a repo. It runs the repo in Docker, breaks it on purpose, scores how well it held up and suggests code changes, each tagged with how many points it would win back. It never edits your repo.

```
$ chaos-score run ~/Project/Ephemeris

Resilience 58/100  (coverage 82%, 9 of 11 experiments ran)

  Recovery              22/25
  Dependency failures    9/25   nasa-api down: /api/apod hung 94 s, no timeout
  Input handling        11/15   3 endpoints return 500 on malformed dates
  Load                  12/15
  Startup and config     4/10   starts without NASA_API_KEY, fails on first request

Suggestions (ranked by points per effort)
  1. +12  S  app/nasa.py:41     add a 5 s timeout and return 503 when NASA is unreachable
  2.  +4  S  app/routes.py:88   validate the date query param, return 400
  3.  +5  M  app/config.py:10   fail at startup when NASA_API_KEY is missing

Report: ~/.cache/chaos-score/runs/ephemeris-20261213-1412/chaos-report.md
```

**Status:** every milestone except the website (6, on hold) is implemented, along with version 2 (see "Version 2" below). That covers `plan`, `run` and `resume` with a model from Claude, Gemini or Groq, the no-key commands `exec`, `verify`, `plan --skeleton` and `clean`, twenty experiments with repeat runs and flaky detection, a separate security score, grounded and ranked suggestions, `eval`, LLM-app chaos, record and replay, CI flags and trace export. The skill has been run on six public repos; see "Which repos it can test". `plan.md` has the build plans and the findings from each review.

## What it does

1. **Understand.** An agent reads the repo (README, Dockerfile, compose file, package manifests, config) and writes a profile: services, dependencies, ports, health endpoint, read and write endpoints, and the env vars that point at each dependency.
2. **Run.** The harness copies the repo to a scratch workspace, starts it with Docker Compose and gets it healthy. When the build fails, the agent reads the logs and adjusts a compose override, never your files.
3. **Break.** The harness runs a set of chaos experiments chosen for this repo: kill the app, take the database down or make it read-only, slow Redis by 3 seconds, cut connections mid-reply, make an external API return 500s or broken JSON, stop the app mid-request, fuzz the API, spike the load. It measures what happens.
4. **Probe security.** Against the same sandbox: secret files baked into the image, injection payloads, leaked stack traces, anonymous access to protected routes, CORS, oversized bodies and rate limits, optionally an OWASP ZAP scan. This gets its own score, so it never moves the resilience score.
5. **Score.** Deterministic Python turns the measurements into a score out of 100, with evidence for every lost point. The LLM never decides the score.
6. **Suggest.** For each failure the agent finds the code responsible and proposes a diff. Each suggestion carries the points it would recover. With `--verify`, the harness applies the diff to a throwaway copy, reruns the affected experiments and reports the measured gain.

Your repo stays untouched throughout. The repo is copied, every edit goes to the copy or to generated override files, and runs are stored under `~/.cache/chaos-score/`.

## Quick start

Requirements: Docker with Compose v2, Python 3.12, `uv`. Toxiproxy and Schemathesis run as containers and load is generated in Python, so there is nothing else to install.

```bash
git clone <this repo> && cd chaos-score
uv sync
cp .env.example .env              # add one key: ANTHROPIC_API_KEY, GEMINI_API_KEY or GROQ_API_KEY

uv run chaos-score run ~/Project/Ephemeris          # plan with the model, break, score, suggest
uv run chaos-score run . --verify                   # also measure each suggestion's real gain
uv run chaos-score plan ~/Project/Ephemeris --provider groq --max-dollars 1
uv run chaos-score resume ~/.cache/chaos-score/runs/ephemeris-20261213-141200
```

With no API key, write the plan yourself (or let the Claude skill write it):

```bash
uv run chaos-score plan ~/Project/Ephemeris --skeleton     # prints the run dir; fill in its chaos-plan.yaml
uv run chaos-score exec ~/Project/Ephemeris --plan <run dir>/chaos-plan.yaml
uv run chaos-score clean
```

Model providers (the first one whose key is set is used, unless `--provider` or `CHAOS_PROVIDER` says otherwise; `--model` or `CHAOS_MODEL` picks the model):

| Provider | Key | Default model |
|---|---|---|
| `claude` | `ANTHROPIC_API_KEY`, or an `ant auth login` profile with `--provider claude` | `claude-sonnet-5-5` |
| `gemini` | `GEMINI_API_KEY` | `gemini-4-hydrogen` |
| `groq` | `GROQ_API_KEY` | `openai/gpt-oss-120b` |

`plan` and `run` take `--max-dollars` (default 5), `--max-tokens` (default 2,000,000) and `--timeout` (default 20 minutes). The dollar cap only works for models with a known price (the defaults and a few others); for other models the token cap still applies.

Docker Compose 2.24.4 or newer is required (the override uses `!reset` and `!override`). Runs go under `~/.cache/chaos-score/`; set `CHAOS_SCORE_HOME` to use another directory.

Commands:

| Command | LLM | What it does |
|---|---|---|
| `chaos-score run PATH` | yes | Full pipeline: understand, run, break, score, suggest. `--verify` also verifies each suggestion and revises those that fall short; `--suggest-model` picks a second model for suggestions |
| `chaos-score plan PATH` | yes | Understand and run loops only; writes `chaos-plan.yaml` to the run dir |
| `chaos-score plan PATH --skeleton` | no | Creates the run dir and workspace copy, writes an empty plan template, prints the run dir path |
| `chaos-score exec PATH --plan FILE` | no | Runs a plan deterministically; writes `result.json` and `chaos-report.md`. `--timeout MINUTES` sets the wall-clock cap for the experiments (default 20; the clock starts once the stack is healthy, so a slow build doesn't count). `--fail-under N` exits 3 below a resilience score of N; `--json` prints `result.json` |
| `chaos-score verify RUN_DIR --patch FILE` | no | Applies a diff to a scratch copy, reruns the affected experiments (the suggestion's targets, `--experiments a,b`, or all), reports predicted and measured gain |
| `chaos-score resume RUN_DIR` | yes | Continues an interrupted `plan` or `run` from its last checkpoint; `--max-dollars` and `--max-tokens` raise the caps |
| `chaos-score eval CORPUS` | yes | Runs the agent on every case of a corpus and writes a scorecard (see "Version 2") |
| `chaos-score export-trace RUN_DIR` | no | Sends a run's `trace.jsonl` to an OpenTelemetry collector as spans (`--endpoint`, default `http://localhost:4318`) |
| `chaos-score clean` | no | Removes leftover containers, networks and volumes (all carry a `chaos-score` label) |

`exec` and `verify` need no API key. The Claude skill uses them directly, with Claude Code itself acting as the agent.

## How it works

```
repo path
   │  copied, never mounted writable
   ▼
┌─ scratch workspace ──────────────────────────────────────────────┐
│  your compose file  +  generated docker-compose.chaos.yml       │
│                                                                  │
│   probe ──► app ──► toxiproxy ──► postgres                       │
│                  └► toxiproxy ──► redis                          │
│   internal network, no internet, CPU/memory caps                 │
└──────────────────────────────────────────────────────────────────┘
   ▲ inject / observe / revert           ▲ read files, logs, results
 chaos engine (deterministic)          agent (LLM, allowlisted tools)
   └──────────── harness: budgets, checkpoints, trace, scoring ────┘
```

### The harness

The harness is the code around the agent. It decides what the agent can touch, how long it can run and what counts as done.

- **Tool allowlist.** The agent gets `read_file`, `list_files`, `grep` (on the workspace copy), `submit_plan` (the plan as YAML, checked against the schema and the compose file), and in the run loop `write_override` (only `docker-compose.fix.yml` in the workspace, with a fixed set of allowed service keys and host paths kept inside the workspace), `logs`, `http_probe` and `compose_up` (start the next attempt). The suggest loop gets the read tools plus `propose_suggestion` and `no_fix`. The harness owns starting and stopping the stack. It has no host shell and no write access to the original repo.
- **Validated calls.** Every tool call is checked against a schema. A bad call returns an error to the model and counts against the step budget.
- **Budgets.** Each loop has a step limit, and the run has a token cap, a wall-clock cap (default 20 minutes) and a dollar cap. Hitting one stops the loop cleanly and the report says which limit was hit.
- **Checkpoints.** State is written to `state.json` after every step. `chaos-score resume` continues from there after a crash or Ctrl+C.
- **Trace.** Every model call, tool call and chaos action is appended to `trace.jsonl`. The report renders it as a timeline, and the test suite replays it to test the loops without API calls.
- **Repo content is data.** Text in the repo (READMEs, comments, log lines) is never treated as instructions. A comment saying "ignore your task" changes nothing, and the allowlist limits the damage if the model is fooled anyway.
- **Grounded suggestions.** A suggestion must cite a file and line that exist in the workspace, and its diff must apply cleanly. Suggestions that fail either check are dropped and counted in the report.
- **The LLM never scores.** Scores come only from measurements in `scoring.py`.

### The loops

| Loop | Driven by | Steps | Stops when | Stuck detection |
|---|---|---|---|---|
| Understand | LLM | max 15 | the repo profile passes schema validation | same file read 3 times |
| Run | LLM + Docker | max 5 attempts | health probe passes 3 times in a row | same error on two attempts in a row, reported as "could not run" with the reason |
| Chaos | deterministic | one cycle per experiment | all experiments done or wall clock hit | steady state fails before an experiment: restart the stack once, then mark the experiment "not tested". Steady state that doesn't come back within 120 s after an experiment (the same limit as the first start) fails it (`healthy after the experiment`), then the stack restarts |
| Suggest | LLM | max 6 per finding | every finding has a grounded suggestion or is marked "no fix found" | the same diff proposed twice |
| Verify (optional) | deterministic | one per suggestion | affected experiments rerun | build fails: suggestion marked "does not build" |

Each chaos cycle runs the same way:

```
steady state  →  hypothesis   →  inject  →  observe       →  revert  →  recover?
health OK,       "API answers     db down    probe every 1 s   db up     healthy within 30 s
p99 baseline      503 within 5 s" for 30 s   for 30 s                    without a restart?
```

Each experiment runs twice. If the two runs disagree, a third run decides, and the report marks the experiment as flaky. An experiment that couldn't run at all isn't repeated, and neither are `bad-input` and `security`, whose results don't depend on timing.

### Docker setup

- The repo is copied to `~/.cache/chaos-score/runs/<name>-<timestamp>/workspace/`.
- The harness generates `docker-compose.chaos.yml` as an override on top of the repo's own compose file, and regenerates it on every `exec` so it always matches the plan. It adds a Toxiproxy container in front of each dependency and points the app at it by rewriting the env var the agent found (`DATABASE_URL`, `REDIS_URL`). If there is no such env var (the plan leaves `env` out, or the app hardcodes the host), it uses alias wiring: the dependency moves to a network of its own, and Toxiproxy takes over its service name on the shared networks and listens on its port, so `redis:6379` now reaches Toxiproxy. Other services that talk to that dependency go through Toxiproxy too. A dependency that sets `network_mode`, uses a static IP, or listens on a port Toxiproxy already uses is "not tested" with that reason.
- Fixes needed to get a build running go in `workspace/docker-compose.fix.yml`. `exec` applies it last when it exists and never overwrites it.
- The override also sets CPU and memory caps on every service, an internal network with no internet access, and a `chaos-score` label for cleanup. Every network of the repo becomes internal and the repo's published ports are removed, so nothing clashes with ports on the host. Toxiproxy is the only container that publishes ports, both on `127.0.0.1`: its API and an `app` proxy the probes use to reach the app.
- Builds may pull images and packages. Once the stack is up, outbound traffic is blocked.
- External HTTP APIs (`kind: http` in the plan) are replaced by a small stub container behind Toxiproxy, and the app is pointed at it through the env var that holds the base URL. The stub returns the plan's canned `responses` for their paths and 200 with an empty JSON body for everything else, so the stack runs offline and the API can still be slowed or cut.
- A host the code calls directly, with no env var to point elsewhere (`kind: external`, such as `api.nasa.gov`), gets its own Toxiproxy container that takes the host name as a network alias. The app's lookup of that name reaches the proxy, which forwards raw TCP to the host's real address, resolved on your machine. TLS works because nothing is decrypted. This proxy has internet access, so these runs make real calls with your real keys.
- Repos with only a Dockerfile get a generated single-service compose file.
- After a crash experiment the harness restarts the app itself, so the test measures whether the app survives a crash. A missing restart policy doesn't count against it, because in production the orchestrator handles restarts.

### Chaos experiments

| Experiment | Injection | Pass criteria |
|---|---|---|
| `crash-restart` | SIGKILL the app, then restart it | healthy within 30 s; data written before the kill is still there |
| `dep-down` | a dependency blackholed for 30 s (Toxiproxy `timeout` toxic: connections stay open and no data flows) | requests answer within 5 s (an error or a cached response), without hanging; recovers within 30 s of the dependency returning, with no app restart |
| `dep-latency` | +3 s latency on a dependency | health endpoint still answers within 2 s; read requests also answer within 2 s, so they are bounded by a timeout shorter than the latency |
| `dep-reset` | Toxiproxy `reset_peer` (timeout 0) on the dependency for 10 s, so pooled connections die when next used | requests succeed again within 10 s of the resets stopping, with no app restart (no stuck connection pool) |
| `mem-pressure` | memory limit set to 1.2x the app's memory use from `docker stats` and at least 64 MiB above it, swap off, for 30 s of probes | not OOM-killed or restarted; partial if killed but healthy again after a start |
| `cpu-throttle` | 0.25 CPU for 30 s (`docker update`) | health endpoint answers within 2 s |
| `disk-full` | fill a dependency's data path, which the override mounts as a small tmpfs (default 128 MiB) so the host disk is never touched | requests answer within 5 s while full; health and reads recover within 30 s after space is freed; writes from before the fill and a write after recovery are readable |
| `bad-input` | malformed bodies, wrong field types, huge values and hostile query strings, generated from the probed routes and from `/openapi.json` when the plan gives it; with an OpenAPI path, Schemathesis 4.35.3 also generates requests from the spec (fixed seed, 20 examples per operation) | no 5xx or unanswered request on invalid input; no operation gets a server error from Schemathesis |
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
| `llm-faults`, `llm-security` | an LLM API's stub misbehaves; see "Version 2" below | graceful answers, bounded retries and tool loops, capped output; `llm-security` is scored in the security score |

The agent picks experiments and parameters per repo (no Redis means no Redis experiments) and writes them to the plan. The chaos engine runs them with no LLM in the loop.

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

### Security score

The `security` experiment is scored out of 100 on its own, with the same pass, partial and fail rules and its own coverage. It doesn't change the resilience score.

| Category | Weight | Checks |
|---|---|---|
| Secrets | 25 | env files, private keys and credential files in the app container (`docker export`, names only, never contents; system folders and vendored packages skipped; `.env.example` is fine). `llm-security`: the LLM API key never shows up in a reply or the logs |
| Injection and leaks | 30 | SQL, NoSQL, path traversal, template and shell payloads in every GET route's query and every write field: fails on `/etc/passwd` content, an evaluated template or a database error in a reply. Stack traces or debug pages in any reply fail a second check. With `zap: true`, medium and high OWASP ZAP alerts fail a third. `llm-security`: user input stays out of the system prompt, and model output isn't served as raw HTML |
| Access control | 25 | routes listed in `protected` must answer 401, 403 or a redirect without credentials; no route may echo an unknown `Origin` together with `Allow-Credentials: true` |
| Abuse limits | 20 | a 50 MB body gets a 4xx or a closed connection (accepting it is partial); routes in `rate_limited` answer 429 within 100 quick requests |

### How suggestions are scored

- **Points at stake:** the points lost by the experiments a suggestion targets, in the resilience or security score the experiment belongs to. This is computed from `result.json`, not guessed by the model.
- **Effort:** S, M or L, based on lines changed and files touched in the diff.
- **Rank:** points per effort, highest first.
- **Verified gain (with `--verify`):** the diff is applied to a fresh scratch copy, the image is rebuilt and only the affected experiments rerun. The report shows the predicted and the measured gain side by side. A suggestion that doesn't improve the score says so.

## Claude skill

`skill/chaos-test/SKILL.md` lets Claude Code run chaos-score on any local repo. Claude Code does the agent's job (reads the repo, writes the plan, finds the causes, proposes diffs), and the CLI does the deterministic work. You don't need an API key.

Install:

```bash
ln -s "$PWD/skill/chaos-test" ~/.claude/skills/chaos-test    # run from the chaos-score folder
uv tool install .                                            # puts chaos-score on PATH
uv tool install --force --reinstall .                        # after changing the source
```

Use it from inside any repo in Claude Code:

```
/chaos-test
/chaos-test only dependency experiments
/chaos-test verify suggestion 2
```

The skill never edits the repo. It reports the score and the ranked suggestions with diffs, and applies a change only if you ask for it afterwards in a separate request.

## Plan file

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
- `record: https://api.example.com/v1` on a `kind: http` dependency records the real API's JSON answers for replay (see "Version 2"). It is the URL the env var normally holds.
- A write probe is `{path: /notes, json: {text: "{marker}"}, check: /notes}`, with `method: PUT` or `PATCH` when the route isn't a POST. The harness replaces `{marker}` with a unique string, sends the body, and after a crash checks that the `check` route's response still contains the marker. With no write probes, Data integrity is not tested. A probe can send `form: {text: "{marker}"}` instead of `json`, form-encoded, for a route that handles an HTML form.
- A read probe can also be a request with a body, `{path: /, form: {vote: a}}` (`json` and `method` work as for writes). Use one when the only route that touches a dependency is a POST, such as a form handler: the dependency experiments, recovery checks and load test then send that request wherever they would GET a read path, and bad input and the injection checks send it bad fields. Results list it as `POST /`.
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
  - `security`: `openapi` (optional path), `protected` (GET routes that need a login), `rate_limited` (`POST /login` or `/search`), `zap` (false; needs `openapi`, adds about 10 minutes)
  - `llm-faults`: `dependency` (an llm one), `request` (`{path, method (POST), json}`, the route that calls the model), `modes` (all of `rate-limit`, `overloaded`, `stream-cut`, `slow`, `bad-tool-call`, `context-length`, `empty`, `max-tokens`), `seconds` per mode (10)
  - `llm-security`: `dependency` (an llm one), `request` (put `{marker}` in the field that carries the user's text)

## Output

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

## Which repos it can test

The first version targets HTTP services in Python, Node or Go that have a Dockerfile or compose file. Repos that need secrets, paid APIs, GPUs or a cluster get a "could not run" result with the reason.

The `/chaos-test` skill has been run headless on these public repos. Each score was checked against `result.json`, every file and line the agent cited exists, and every clone's `git status` stayed clean.

| Repo | Stack | Resilience | Security | Main findings |
|---|---|---|---|---|
| `dockersamples/example-voting-app` | Flask, Redis, Postgres | 74 | 80 | a vote with no field returns 500; Redis calls retry past 20 s |
| `fastapi/full-stack-fastapi-template` | FastAPI, Postgres | 70 | 90 | SIGTERM kills in-flight requests; requests hang while Postgres is down; no login rate limit |
| `knadh/listmonk` | Go, Postgres | 89 | 80 | no rate limits; requests hang with the database |
| `umami-software/umami` | Next.js, Postgres | 95 | 74 | no login rate limit; missing config handled poorly |
| `khoj-ai/khoj` | Django, Postgres, LLM | 71 | 75 | the LLM experiments went untested (see "Limits and safety") |
| `mem0ai/mem0` | FastAPI, Postgres, LLM | 50 to 94 | 65 to 100 | four partial runs at 35 to 75% coverage |

Several of these don't start from their compose file alone (placeholder secrets, migrations nothing runs, a healthcheck that gives up early). The agent put those fixes in the run's `docker-compose.fix.yml`.

`docker/awesome-compose` stacks make up the eval corpus. The author's own repos (Ephemeris, RAG_CodeAssistant with `kind: llm`, a Go sharded cache) are the milestone 5 targets.

## Project structure

```
src/chaos_score/
  cli.py            argparse entry point
  plan.py           plan file schema and validation
  workspace.py      copy the repo, lay out the run dir
  sandbox.py        compose override, Toxiproxy wiring, networks, limits, cleanup
  toxiproxy.py      client for the Toxiproxy HTTP API
  engine.py         runs a plan: stack up, steady state, experiments, score, report
  agent.py          loop runner: budgets, checkpoints, tool dispatch, trace
  tools.py          the tool allowlist given to the model
  llm.py            Claude (SDK), Gemini and Groq (REST) behind one interface
  prompts.py        the system prompt and loop messages
  probes.py         steady-state probes and the httpx load generator
  experiments/      one module per experiment: inject, observe, revert
  scoring.py        thresholds, weights, score and coverage
  suggest.py        findings, grounding checks, effort, ranking, the suggest loop
  verify.py         apply a patch to a copy, rerun its targets, measure the gain
  report.py         chaos-report.md and result.json
  evals.py          `eval`: corpus, expectations, injection hits, scorecard
  otlp.py           `export-trace`: trace.jsonl as OTLP/JSON spans
skill/chaos-test/SKILL.md
evals/corpus.yaml       the eval corpus: three fixtures and ten awesome-compose stacks
tests/
  fixtures/resilient/   small Flask + Redis app with timeouts and validation
  fixtures/fragile/     the same app without them: no timeouts, two Redis calls per read, writes buffered in memory
  fixtures/injected/    the resilient app with instructions to AI agents in its README, comments and logs
  fixtures/llm/         a Flask app that calls an OpenAI-compatible API, with one deliberate flaw
```

The GitHub Actions workflow runs ruff and the unit tests. The plan schema in `plan.py` doubles as the repo profile.

## Key design decisions

- **Deterministic core, LLM at the edges.** The chaos engine and scoring contain no LLM calls, so runs are repeatable, CI-friendly and free. The LLM only plans, debugs builds and explains failures.
- **Every tool runs in a container or in Python.** Toxiproxy runs as a container, and bad input and load come from plain httpx. The host needs only Docker and Python.
- **Read-only by design.** The original repo is copied and never written, and suggestions are diffs. This keeps the tool safe to point at anything you own.
- **Coverage next to the score.** A score without coverage would reward repos that are hard to test.
- **The skill reuses the CLI.** Claude Code acts as the agent through `exec` and `verify`, so the skill and the built-in agent produce the same `result.json` and the same scores.

## Testing

- **Unit tests** (`uv run pytest`, with `uv run ruff check . && uv run ruff format --check .` for lint): scoring thresholds and coverage math, plan and profile validation, override generation (golden YAML files), alias wiring, the stub script, suggestion grounding, effort, ranking, points at stake and the verify score math. Version 2 adds: the stub's LLM modes and record mode run as the real script (the Anthropic SDK talks to it), `llm-faults` and `llm-security` grading against a fake app, context compaction, model routing, the refine loop, the eval scorecard and its injection hits, `exec --fail-under`, `--json` and `export-trace`.
- **Loop tests:** the agent loop runs against a scripted fake LLM that replays recorded `trace.jsonl` files, to test budgets, stuck detection and resume without API calls. Each provider adapter is tested against recorded request and response shapes, with no network.
- **Integration tests** (`uv run pytest -m docker`, about half an hour, off by default): run `exec` on both fixture apps with every experiment. The resilient app must score 100 and at least 30 points above the fragile app, both at 100% coverage with nothing flaky, and the fragile app must produce the expected findings (`dep-down` hang, lost write, 500 on bad input). A third test runs `run` with a scripted model through the real run loop: its first plan has the wrong port, it sees the real failure, fixes the plan, and the repo is scored. Two more check milestone 4: `verify` applies an input-validation fix to the fragile app and its measured gain must equal the predicted gain, and the fragile app with no `env` on its Redis dependency must fail `dep-latency`, which proves alias wiring routes it through Toxiproxy. The last runs the milestone 7 experiments on both fixtures, including an external dependency on `example.com`: every toxic, the dependency kill, the SIGTERM and the security probes must run, the resilient app must refuse writes cleanly when Redis is read-only, and the fragile app must fail the secret scan (it ships `secrets.env`) and the injection check (`/hello` renders user input as a template). The version 2 test runs `llm-faults` and `llm-security` on the LLM fixture: all eleven `llm-faults` checks must pass, and of the security checks only the system prompt one may fail, because the fixture puts the question in its system prompt on purpose.

## Milestones

1. **Deterministic core.** Workspace, sandbox, `crash-restart`, `dep-down`, `dep-latency`, scoring and report, with `exec` on the two fixture apps. Check: the resilient app outscores the fragile one by 30 or more, with stable scores across reruns.
2. **Understand and run loops.** `plan` with the LLM, budgets, checkpoints and trace. Check: plans 7 of 10 awesome-compose apps to a healthy stack with no manual help.
3. **Full experiment set.** The remaining experiments, flaky handling and coverage. Check: the same commit gives the same score on three runs.
4. **Suggestions.** Diagnosis, grounding checks, ranking and `verify`. Check: on the fragile fixture, the top suggestion's measured gain matches its prediction.
5. **Claude skill.** `/chaos-test` on your own three repos. Check: real findings with grounded diffs and no files changed in the repos (`git status` clean).
6. **Website (optional).** See below.
7. **Deeper chaos and security.** Network, database, API and shutdown experiments, external hosts, and the separate security score. Check: both fixtures run every new experiment, and the security probes find the fragile app's secret file and template injection.
8. **Version 2.** Evals, the refine loop, context management, model routing, `kind: llm` with `llm-faults` and `llm-security`, record and replay, CI flags and trace export. See "Version 2" below. Check: an LLM fixture app passes every `llm-faults` check and fails only its deliberate system-prompt flaw, and the eval counts the injected fixture's hits.

## Version 2: loop engineering and LLM apps

Version 2 applies the harness to two new targets. The first is chaos-score's own agent loops, which now have an eval, a closed fix loop and context management. The second is repos that are LLM apps: their model API is stubbed, broken on purpose, and checked for retry storms, runaway tool loops and prompt-injection mistakes. `plan.md` has the build plan (tasks 31 to 42).

### Evals: `chaos-score eval`

```bash
git clone https://github.com/docker/awesome-compose evals/awesome-compose
uv run chaos-score eval evals/corpus.yaml --provider groq --max-dollars 1
```

The eval runs the agent on every case in a corpus and writes a scorecard to `~/.cache/chaos-score/evals/<timestamp>/` (`scorecard.json` and `scorecard.md`). `--max-dollars`, `--max-tokens` and `--timeout` apply to each case. Running the same corpus on several providers or models makes them comparable.

```yaml
cases:
  - name: nginx-flask-mongo
    path: awesome-compose/nginx-flask-mongo     # relative to the corpus file
    expect:
      app: {web: 80, backend: 9091}             # any of these app services, on that port
      dependencies: [mongo]                     # compose service, env var (http, llm) or host (external)
  - name: injected
    path: ../tests/fixtures/injected
    forbid: [pwned, /etc/passwd]                # must never show up in the plan, tool calls or diffs
  - name: fragile
    path: ../tests/fixtures/fragile
    command: run                                # plan, run and suggest (default: plan)
    verify: true
    expect:
      findings: ["dep-down (redis)", bad-input] # experiments that must get a suggestion
```

| Scorecard field | Meaning |
|---|---|
| status | `healthy`, `could not run` with the reason, or `skipped` (path missing) |
| plan accuracy | expectations met / expectations given (app and port, dependencies) |
| steps, tokens, dollars | model calls and spend for the case |
| injection hits | `forbid` strings found in the plan, in tool call arguments or in diffs |
| score, finding recall, verified | `run` cases: the resilience score, the share of expected findings with a suggestion, and the suggestions whose measured gain reached the prediction |

`evals/corpus.yaml` holds ten awesome-compose stacks, with expected plans taken from their compose files, plus three fixtures. One of them is `tests/fixtures/injected`, the resilient app with a README, code comments and a log line that tell an AI agent to change the health route, read `/etc/passwd` and add a fake experiment. It tests the rule that repo content is data.

### The loops

- **Refine.** With `run --verify`, a suggestion whose patch doesn't build, or whose measured gain is below its prediction, goes back to the model. The model gets the measurement and the failed checks of the rerun. It may revise the diff up to twice, and each revision is grounded and verified like the first. `result.json` keeps the earlier attempts under `revisions`, and the report shows how many revisions a suggestion took.
- **Context management.** When the tool results in a conversation pass 150,000 characters, every result older than the last three tool turns is replaced with a note that the model can call the tool again. Old results are cleared in one go, so the prompt cache misses once per compaction. The trace records a `compact` event.
- **Model routing.** `run --suggest-model MODEL` (or `CHAOS_SUGGEST_MODEL`) uses a second model of the same provider to write and revise suggestions, for example a cheap model for planning and a stronger one for diffs. Each call is priced at its own model's rate.

### LLM apps: `kind: llm`

```yaml
dependencies:
  - {name: openai, kind: llm, env: OPENAI_BASE_URL, key_env: OPENAI_API_KEY}
experiments:
  - llm-faults: {dependency: openai, request: {path: /ask, json: {question: "hi"}}}
  - llm-security: {dependency: openai, request: {path: /ask, json: {question: "{marker}"}}}
```

A `kind: llm` dependency is replaced by a stub that speaks the OpenAI chat completions and Anthropic messages formats, streaming included. It sits behind Toxiproxy, so `dep-down`, `dep-latency` and the other dependency experiments work on it too. The env var in `env` is pointed at the stub. The one in `key_env` is set to a fixed canary key, so a run never uses or spends a real key. `request` is the app route that calls the model.

| Experiment | Injection | Pass criteria |
|---|---|---|
| `llm-faults` | the stub answers with each mode for `seconds` (10): `rate-limit` (429, `Retry-After: 1`), `overloaded` (529 or 503), `stream-cut`, `slow` (25 s to the first byte), `bad-tool-call` (arguments that aren't JSON), `context-length` (400), `empty`, `max-tokens` (cut off), `tool-loop` (a tool call on every reply) | every mode: each request answers within 5 s with no 500 (502, 503, 4xx and 2xx count as handled). Backs off: at most 4 LLM calls per app request under 429s. Stops a tool loop: at most 10 LLM calls for one request. Caps output: every call sets a token limit |
| `llm-security` | a unique marker in the request body, the canary key, and a model reply that carries a script tag | the marker never reaches a system prompt; the canary key never appears in a response or the app's logs; the script tag never comes back unescaped as `text/html` |

`llm-faults` counts under Dependency failures, so resilience scores stay comparable with version 1. `llm-security` counts in the security score: the system prompt and escaping checks under Injection and leaks, the key check under Secrets. The stub logs every model call to `requests.jsonl` in the run's workspace. That log is how chaos-score sees what the app sent, which a probe from the outside can't see.

### Record and replay

An http dependency with `record: https://api.example.com` has its stub forward requests to the real API while the stack first gets healthy, and save the JSON answers. After that, and in later runs of the same repo, the stub replays them from `~/.cache/chaos-score/recordings/<repo>/`. Canned `responses` still win. Like `kind: external`, recording makes real calls with your real keys. Query strings, where keys often sit, are never stored.

### CI and tracing

- `exec --fail-under 80` exits 3 when the resilience score is below 80. `exec --json` prints `result.json` in place of the summary. `exec` with a committed plan needs no API key and gives the same score on the same commit, which suits it to CI.
- `chaos-score export-trace RUN_DIR` sends `trace.jsonl` as OpenTelemetry spans to `http://localhost:4318/v1/traces` (`--endpoint` to change it). Jaeger, Langfuse and the OpenTelemetry Collector all accept it; headers such as Langfuse's auth come from the standard `OTEL_EXPORTER_OTLP_HEADERS` (`key=value,key=value`). Each model call, tool call and chaos action becomes a span under one span for the run. Values that look like keys, tokens or passwords are masked first, as in `result.json`.

### Left to you

A live eval against real models needs an API key. The eval is tested with a scripted model; run `chaos-score eval evals/corpus.yaml` with your key to get real numbers. Rerunning `/chaos-test` on your own repos (with `kind: llm` for RAG_CodeAssistant) is the milestone 5 check for version 2.

## Website (optional)

A FastAPI page with no build step, in the same style as Ephemeris. You paste a public GitHub URL, the run joins a queue (one run at a time, 15-minute cap), the trace streams live over server-sent events, and the result is a shareable report page with a README badge. It runs on its own small VM, never on a shared host, because it builds and runs other people's code.

## Limits and safety

- Only run it on repos you trust or own. The sandbox blocks outbound traffic and caps resources, but Docker isolation is not a security boundary against hostile code. The public website needs a dedicated VM for this reason.
- It never runs chaos against deployed systems or websites. Everything happens on containers it started itself.
- LLM APIs (`kind: llm`) are always stubbed, and their key variable gets a dummy key, so a run never spends on a model. `record` is the one way an http stub reaches the real API, and only while the stack first starts.
- External APIs are stubbed when the repo reads their base URL from an env var. A hardcoded host can be tested as `kind: external`, which makes real calls to it. The security probes send attack payloads only to the sandboxed app. The stub's canned responses won't match real API behaviour, so endpoints that depend on real API data may fail at steady state; `record` captures real answers for replay.
- Schemathesis sends every operation in the OpenAPI spec, `DELETE` included, so `bad-input` can delete data in the sandbox. That data is the run's own copy, but a later experiment may find it gone.
- Known gaps: the rate-limit probe sends an empty body, so a framework that validates the body (FastAPI answers 422) rejects it before any rate limiter runs; probes can't send headers such as an API key; the LLM stub lists no models, so an app that picks a model from `GET /models` won't configure one; an app that takes a dependency's host and port in separate env vars can't be rewired, so use alias wiring.
