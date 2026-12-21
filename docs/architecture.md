# How it works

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

## The harness

The harness is the code around the agent. It decides what the agent can touch, how long it can run and what counts as done.

- **Tool allowlist.** The agent gets `read_file`, `list_files`, `grep` (on the workspace copy), `write_dockerfile` (only `Dockerfile.chaos` in the workspace, for a repo with no Docker setup), `submit_plan` (the plan as YAML, checked against the schema and the compose file), and in the run loop `write_override` (only `docker-compose.fix.yml` in the workspace, with a fixed set of allowed service keys and host paths kept inside the workspace), `logs`, `http_probe` and `compose_up` (start the next attempt). The suggest loop gets the read tools plus `propose_suggestion` and `no_fix`. The harness owns starting and stopping the stack. It has no host shell and no write access to the original repo.
- **Validated calls.** Every tool call is checked against a schema. A bad call returns an error to the model and counts against the step budget.
- **Budgets.** Each loop has a step limit, and the run has a token cap, a wall-clock cap (default 20 minutes) and a dollar cap. Hitting one stops the loop cleanly and the report says which limit was hit.
- **Checkpoints.** State is written to `state.json` after every step. `chaos-score resume` continues from there after a crash or Ctrl+C.
- **Trace.** Every model call, tool call and chaos action is appended to `trace.jsonl`. The report renders it as a timeline, and the test suite replays it to test the loops without API calls.
- **Repo content is data.** Text in the repo (READMEs, comments, log lines) is never treated as instructions. A comment saying "ignore your task" changes nothing, and the allowlist limits the damage if the model is fooled anyway.
- **Grounded suggestions.** A suggestion must cite a file and line that exist in the workspace, and its diff must apply cleanly. Suggestions that fail either check are dropped and counted in the report.
- **The LLM never scores.** Scores come only from measurements in `scoring.py`.
- **Context management.** When the tool results in a conversation pass 150,000 characters, every result older than the last three tool turns is replaced with a note that the model can call the tool again. Old results are cleared in one go, so the prompt cache misses once per compaction. The trace records a `compact` event.
- **Model routing.** `run --suggest-model MODEL` (or `CHAOS_SUGGEST_MODEL`) uses a second model of the same provider to write and revise suggestions, for example a cheap model for planning and a stronger one for diffs. Each call is priced at its own model's rate.

## The loops

| Loop | Driven by | Steps | Stops when | Stuck detection |
|---|---|---|---|---|
| Understand | LLM | max 15 | the repo profile passes schema validation | same file read 3 times |
| Run | LLM + Docker | max 5 attempts | health probe passes 3 times in a row | same error on two attempts in a row, reported as "could not run" with the reason |
| Chaos | deterministic | one cycle per experiment | all experiments done or wall clock hit | steady state fails before an experiment: restart the stack once, then mark the experiment "not tested". Steady state that doesn't come back within 120 s after an experiment (the same limit as the first start) fails it (`healthy after the experiment`), then the stack restarts |
| Suggest | LLM | max 6 per finding | every finding has a grounded suggestion or is marked "no fix found" | the same diff proposed twice |
| Verify (optional) | deterministic | one per suggestion | affected experiments rerun | build fails: suggestion marked "does not build" |
| Refine (with `--verify`) | LLM | up to 2 revisions per suggestion | the measured gain reaches the prediction | a revision is grounded and verified like the first |

Each chaos cycle runs the same way:

```
steady state  →  hypothesis   →  inject  →  observe       →  revert  →  recover?
health OK,       "API answers     db down    probe every 1 s   db up     healthy within 30 s
p99 baseline      503 within 5 s" for 30 s   for 30 s                    without a restart?
```

With `run --verify`, a suggestion whose patch doesn't build, or whose measured gain is below its prediction, goes back to the model with the measurement and the failed checks of the rerun. `result.json` keeps the earlier attempts under `revisions`, and the report shows how many revisions a suggestion took.

Each experiment runs twice. If the two runs disagree, a third run decides, and the report marks the experiment as flaky. An experiment that couldn't run at all isn't repeated, and neither are `bad-input` and `security`, whose results don't depend on timing.

## Docker setup

- The repo is copied to `~/.cache/chaos-score/runs/<name>-<timestamp>/workspace/`.
- The harness generates `docker-compose.chaos.yml` as an override on top of the repo's own compose file, and regenerates it on every `exec` so it always matches the plan. It adds a Toxiproxy container in front of each dependency and points the app at it by rewriting the env var the agent found (`DATABASE_URL`, `REDIS_URL`). If there is no such env var (the plan leaves `env` out, or the app hardcodes the host), or the variable holds only the host name with the port in another variable (`DB_HOST=db`), it uses alias wiring: the dependency moves to a network of its own, and Toxiproxy takes over its service name on the shared networks and listens on its port, so `redis:6379` now reaches Toxiproxy. Other services that talk to that dependency go through Toxiproxy too. A dependency that sets `network_mode`, uses a static IP, or listens on a port Toxiproxy already uses is "not tested" with that reason.
- Fixes needed to get a build running go in `workspace/docker-compose.fix.yml`. `exec` applies it last when it exists and never overwrites it.
- The override also sets CPU and memory caps on every service, an internal network with no internet access, and a `chaos-score` label for cleanup. Every network of the repo becomes internal and the repo's published ports are removed, so nothing clashes with ports on the host. Toxiproxy is the only container that publishes ports, both on `127.0.0.1`: its API and an `app` proxy the probes use to reach the app.
- Builds may pull images and packages. Once the stack is up, outbound traffic is blocked.
- External HTTP APIs (`kind: http` in the plan) are replaced by a small stub container behind Toxiproxy, and the app is pointed at it through the env var that holds the base URL. The stub returns the plan's canned `responses` for their paths and 200 with an empty JSON body for everything else, so the stack runs offline and the API can still be slowed or cut.
- A host the code calls directly, with no env var to point elsewhere (`kind: external`, such as `api.nasa.gov`), gets its own Toxiproxy container that takes the host name as a network alias. The app's lookup of that name reaches the proxy, which forwards raw TCP to the host's real address, resolved on your machine. TLS works because nothing is decrypted. This proxy has internet access, so these runs make real calls with your real keys.
- An http dependency with `record: https://api.example.com` has its stub forward requests to the real API while the stack first gets healthy, and save the JSON answers. After that, and in later runs of the same repo, the stub replays them from `~/.cache/chaos-score/recordings/<repo>/`. Canned `responses` still win. Recording makes real calls with your real keys. Query strings, where keys often sit, are never stored.
- Repos with only a Dockerfile get a generated single-service compose file. A repo with neither gets a `Dockerfile.chaos` from the agent (`write_dockerfile` in the built-in agent, a file in the run's workspace with the skill), and the plan says `compose: Dockerfile.chaos`. "Starts with no manual steps" is then partial at best.
- When the stack never gets healthy, `result.json` and the report carry a static review of the workspace: HTTP calls with no timeout, debug mode left on, no health route, each with its file and line. It is pattern matching, so it is listed apart and never scored. `chaos-score review PATH` runs it on its own.
- A `frontend` plan adds a `chaos-browser` tool service: Python slim with Playwright's headless Chromium shell, built on first use and cached as `chaos-score-browser:<playwright version>`. It runs on the internal network and reaches the site through the same Toxiproxy gateway as the probes.
- After a crash experiment the harness restarts the app itself, so the test measures whether the app survives a crash. A missing restart policy doesn't count against it, because in production the orchestrator handles restarts.
