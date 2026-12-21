# Results on public repos

The `/chaos-test` skill was run headless (`claude -p "/chaos-test"`) on a fresh clone of each repo, with Claude Code as the agent and no model API key. For every run:

- each score was checked against the run's `result.json`
- every file and line the agent cited was checked against the repo
- `git status` in the clone stayed clean afterwards

## Summary

| Repo | Stack | Resilience | Security |
|---|---|---|---|
| `dockersamples/example-voting-app` | Flask, Redis, Postgres | 74 (90% coverage) | 80 |
| `fastapi/full-stack-fastapi-template` | FastAPI, Postgres | 70 (90%) | 90 |
| `knadh/listmonk` | Go, Postgres | 89 (100%) | 80 |
| `umami-software/umami` | Next.js, Postgres | 95 (100%) | 74 |
| `khoj-ai/khoj` | Django, Postgres, LLM | 71 (100%) | 75 |
| `mem0ai/mem0` | FastAPI, Postgres, LLM | 50 to 94 (35 to 75%) | 65 to 100 |

## example-voting-app

| Category | Score | Main finding |
|---|---|---|
| Recovery | 25/25 | |
| Dependency failures | 16.67/25 | Redis down: 12 of 30 votes got no response within 20 s; with +3 s latency a vote took 9 s |
| Input handling | 0/15 | `POST /` with no form fields returns 500 |
| Load | 15/15 | 0 of 14,512 requests failed at 200 users |
| Startup and config | 10/10 | |
| Abuse limits | 0/20 | a 50 MB body to `POST /` returns 500 |

- `vote/app.py:34` reads `request.form['vote']`, and the compose file runs Flask in debug mode, which turns the missing key into a 500. The top suggestion (+16.7) reads it with `.get()` and returns 400 for anything but `a` or `b`.
- `vote/app.py:21` creates `Redis(socket_timeout=5)` with redis-py's default retries, so a blackholed Redis holds a request past 20 s, and nothing catches `RedisError` at line 37. Suggestion 2 (+9.3) sets a 1 s timeout, no retries and a 503.
- The Postgres healthcheck gave up before a fresh volume finished initializing, so the agent added a 60 s `start_period` in the run's fix file.
- Only the `vote` service was probed, so the Postgres path through `worker` and `result` is unmeasured.

The first two runs scored 100/100 and meant nothing: the only Redis route is a form POST, and the probes were GETs, so the Redis experiments measured a static CSS file. That led to read probes with a body (`{path: /, form: {vote: a}}`) and to the skill rule that every dependency needs a probe on a route that calls it.

## full-stack-fastapi-template

| Category | Score | Main finding |
|---|---|---|
| Recovery | 9/25 | SIGTERM ignored, exit 137; 20 of 20 in-flight requests failed |
| Dependency failures | 19/25 | Postgres down: 25 of 30 requests got no response within 20 s |
| Input handling | 15/15 | 0 of 167 invalid requests got a 5xx |
| Load | 9/15 | 600 of 697 requests failed at 200 users (flaky) |
| Startup and config | 10/10 | every missing variable stops startup and is named in the logs |
| Abuse limits | 10/20 | login and signup never answered 429 |

- Login is the only public route that reads the database, so the read probe was the `POST /api/v1/login/access-token` form.
- Suggestion 1 (+13.9): start uvicorn with `--timeout-graceful-shutdown 8` (`backend/Dockerfile:65`), since `fastapi run` has no such flag.
- Suggestion 3 (+3.1): answer 503 after 5 s when Postgres is unreachable; `create_engine` at `backend/app/core/db.py:7` sets only `pool_pre_ping`.
- The load failures are mostly the deliberate password-hash cost of every login.
- The stack doesn't start from `compose.yml` alone: config refuses the `changethis` secrets outside development, and nothing runs the migrations. The fix file replaced the secrets and ran `scripts/prestart.sh`.
- This run found a chaos-score bug: the masker read `access-token:` in a route as a secret name and hid the word after it. Fixed.

## listmonk

- Dependency failures 16/25: with the database down, 25 of 30 requests got no response within 20 s.
- Startup and config 8/10: the app exits without `LISTMONK_db__password`, but the log never names it.
- Abuse limits 0/20: `/admin/login`, `/admin/forgot` and the public subscription route never answered 429.
- Its `dep-restart` failure was a chaos-score bug. `disk-full` turns the database's data path into a tmpfs for the whole run, so restarting the database wiped its schema. Plans with both on one service are now refused.

## umami

- Startup and config 5/10: without `DATABASE_URL` the app exits, but the logs don't name the variable.
- Abuse limits 0/20: login, 2FA verify and `/api/send` never answered 429.
- Access control lost 6 points to a plan mistake (`GET /api/users` answers 405), not an app bug.

## khoj

- Dependency failures 8.33/25: with Postgres down, 25 of 30 requests got no response within 20 s.
- Input handling 2.5/15: 29 of 75 Schemathesis operations got a server error.
- Secrets 0/25: `src/interface/web/.env.development` and `.env.production` are baked into the image.
- The LLM experiments went untested: the stub answers `GET /models` with an empty list, so khoj never configured a chat model.
- Schemathesis called `DELETE /api/self` in the sandbox.

## mem0

Four partial runs, so the numbers are rough:

| Run | Resilience | Security |
|---|---|---|
| main | 50 (75% coverage) | 65 |
| Postgres rerun | 90 (60%) | |
| LLM | 94 (35%) | 100 (55%) |

- The server needed a `.env` (copied from `.env.example`, with dummy secrets and auth disabled) in the clone. It is gitignored.
- The rate-limit check is a false failure here: the probe sends an empty body, so FastAPI answers 422 before slowapi runs.
- It also hit the `disk-full` and `dep-restart` tmpfs bug.

## What the runs changed in chaos-score

- Read probes can send POST, PUT or PATCH with a JSON or form body.
- Plans with `disk-full` on a service that `dep-restart` restarts are refused.
- The skill requires a probe route that calls each dependency, and requires the agent to say so above the scores when one went untested.
- The secret masker leaves route names alone.
