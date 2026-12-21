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

## What it does

1. **Understand.** An agent reads the repo (README, Dockerfile, compose file, package manifests, config) and writes a profile: services, dependencies, ports, health endpoint, read and write endpoints, and the env vars that point at each dependency.
2. **Run.** The harness copies the repo to a scratch workspace, starts it with Docker Compose and gets it healthy. When the build fails, the agent reads the logs and adjusts a compose override, never your files. A repo with no Docker setup gets a `Dockerfile.chaos` written by the agent; if nothing builds, the run ends with a static review of the code instead of a score.
3. **Break.** The harness runs a set of chaos experiments chosen for this repo: kill the app, take the database down or make it read-only, slow Redis by 3 seconds, cut connections mid-reply, make an external API return 500s or broken JSON, stop the app mid-request, fuzz the API, spike the load. It measures what happens.
4. **Probe security.** Against the same sandbox: secret files baked into the image, injection payloads, leaked stack traces, anonymous access to protected routes, CORS, oversized bodies and rate limits, optionally an OWASP ZAP scan. This gets its own score, so it never moves the resilience score. A website (a static site or single-page app) is loaded in a headless browser while its API fails, and gets a separate frontend score.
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

`plan` and `run` take `--max-dollars` (default 5), `--max-tokens` (default 2,000,000) and `--timeout` (default 20 minutes). Only models with a known price (the defaults and a few others) add to the dollar total, so with other models it is a lower bound and the token cap is the real limit.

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
| `chaos-score eval CORPUS` | yes | Runs the agent on every case of a corpus and writes a scorecard ([docs/evals-and-ci.md](docs/evals-and-ci.md)) |
| `chaos-score export-trace RUN_DIR` | no | Sends a run's `trace.jsonl` to an OpenTelemetry collector as spans (`--endpoint`, default `http://localhost:4318`) |
| `chaos-score review PATH` | no | Static review of a repo that can't run: HTTP calls with no timeout, debug mode, no health route, each with file and line. Not scored |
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

The agent works through a tool allowlist with step, token, dollar and time budgets, a checkpoint after every step and a trace of every call. Repo content is treated as data, never as instructions. Suggestions must cite real lines and apply cleanly. Twenty-one experiments cover crashes, dependency outages and slowdowns, cut connections, database restarts and read-only mode, broken upstream and LLM APIs, SIGTERM mid-request, bad input, CPU, memory and disk pressure, load, and websites whose API fails. Each returns pass, partial or fail from fixed thresholds, and the scores are weighted per category:

| Resilience | Weight | Security | Weight | Frontend | Weight |
|---|---|---|---|---|---|
| Recovery | 25 | Secrets | 25 | Error handling | 40 |
| Dependency failures | 25 | Injection and leaks | 30 | Recovery | 20 |
| Input handling | 15 | Access control | 25 | Speed | 20 |
| Load | 15 | Abuse limits | 20 | Security | 20 |
| Startup and config | 10 | | | | |
| Data integrity | 10 | | | | |

Untested experiments leave the denominator, and every score is printed with its coverage.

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

## Results

The skill has been run on eight public repos, two of them with no Docker setup. Every score was checked against `result.json`, every cited file and line exists, and no clone was changed. Details, category scores and suggested fixes are in [docs/results.md](docs/results.md).

| Repo | Resilience | Security | Main findings |
|---|---|---|---|
| `dockersamples/example-voting-app` | 74 | 80 | a vote with no field returns 500; Redis calls retry past 20 s |
| `fastapi/full-stack-fastapi-template` | 70 | 90 | SIGTERM kills in-flight requests; requests hang while Postgres is down |
| `knadh/listmonk` | 89 | 80 | no rate limits; requests hang with the database |
| `umami-software/umami` | 95 | 74 | no login rate limit; missing config isn't named in the logs |
| `khoj-ai/khoj` | 71 | 75 | requests hang with Postgres; `.env` files baked into the image |
| `mem0ai/mem0` | 50 to 94 | 65 to 100 | partial runs at 35 to 75% coverage |
| `gothinkster/react-redux-realworld-example-app` | Frontend 70 | | an API error throws in three pages' reducers; no security headers |
| `pallets/flask` tutorial (flaskr) | 82 | 90 | `flask run` ignores SIGTERM; no login rate limit |

## Docs

| Doc | What's in it |
|---|---|
| [architecture.md](docs/architecture.md) | the harness, the agent loops, the Docker sandbox and Toxiproxy wiring |
| [experiments.md](docs/experiments.md) | every experiment with its injection and pass criteria, LLM apps, scoring rules, the security score, how suggestions are ranked |
| [plan-file.md](docs/plan-file.md) | the plan format, every parameter and default, the files a run writes |
| [evals-and-ci.md](docs/evals-and-ci.md) | `chaos-score eval`, CI flags and OpenTelemetry trace export |
| [testing.md](docs/testing.md) | what the unit, loop and Docker integration tests cover |
| [results.md](docs/results.md) | full results on the eight public repos |

Tests: `uv run pytest` (unit, a few seconds), `uv run pytest -m docker` (integration, about half an hour), `uv run ruff check .` for lint.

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
  review.py         static review for a repo that can't run
  evals.py          `eval`: corpus, expectations, injection hits, scorecard
  otlp.py           `export-trace`: trace.jsonl as OTLP/JSON spans
skill/chaos-test/SKILL.md
docs/                   reference docs and results
evals/corpus.yaml       the eval corpus: three fixtures and ten awesome-compose stacks
tests/
  fixtures/resilient/   small Flask + Redis app with timeouts and validation
  fixtures/fragile/     the same app without them: no timeouts, two Redis calls per read, writes buffered in memory
  fixtures/injected/    the resilient app with instructions to AI agents in its README, comments and logs
  fixtures/llm/         a Flask app that calls an OpenAI-compatible API, with one deliberate flaw
  fixtures/website/     a static site that handles its API failing: time limit, error message, retry
  fixtures/website-fragile/  the same site with no error handling, a fake key, a source map, no headers
```

The GitHub Actions workflow runs ruff and the unit tests. The plan schema in `plan.py` doubles as the repo profile.

## Key design decisions

- **Deterministic core, LLM at the edges.** The chaos engine and scoring contain no LLM calls, so runs are repeatable, CI-friendly and free. The LLM only plans, debugs builds and explains failures.
- **Every tool runs in a container or in Python.** Toxiproxy runs as a container, and bad input and load come from plain httpx. The host needs only Docker and Python.
- **Read-only by design.** The original repo is copied and never written, and suggestions are diffs. This keeps the tool safe to point at anything you own.
- **Coverage next to the score.** A score without coverage would reward repos that are hard to test.
- **The skill reuses the CLI.** Claude Code acts as the agent through `exec` and `verify`, so the skill and the built-in agent produce the same `result.json` and the same scores.

## Limits and safety

- The first `frontend` run builds a headless-browser image (Python slim plus Chromium's headless shell, about 900 MB) and caches it. Other runs never pull it.
- Only run it on repos you trust or own. The sandbox blocks outbound traffic and caps resources, but Docker isolation is not a security boundary against hostile code.
- It never runs chaos against deployed systems or websites. Everything happens on containers it started itself.
- LLM APIs (`kind: llm`) are always stubbed, and their key variable gets a dummy key, so a run never spends on a model. `record` is the one way an http stub reaches the real API, and only while the stack first starts.
- External APIs are stubbed when the repo reads their base URL from an env var. A hardcoded host can be tested as `kind: external`, which makes real calls to it. The security probes send attack payloads only to the sandboxed app. The stub's canned responses won't match real API behaviour, so endpoints that depend on real API data may fail at steady state; `record` captures real answers for replay.
