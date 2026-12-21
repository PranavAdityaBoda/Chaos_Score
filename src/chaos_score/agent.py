"""The harness around the model: the understand and run loops, budgets, checkpoints and trace.

`plan` runs understand -> run and writes chaos-plan.yaml. `run` continues into `exec`, then the
suggest loop, and with `--verify` verifies each suggestion. Every step
is checkpointed to state.json, so `resume` continues an interrupted run where it stopped.
"""

import json
import re
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from chaos_score import engine, prompts, report, sandbox, suggest, tools, verify
from chaos_score.llm import LLM, LLMError, Message, Reply
from chaos_score.plan import PlanError, parse_plan
from chaos_score.sandbox import ComposeError
from chaos_score.tools import ToolContext
from chaos_score.workspace import PLAN_FILE, WORKSPACE, copy_repo, new_run_dir, slug

UNDERSTAND_STEPS = 15
MAX_ATTEMPTS = 5
STEPS_PER_ATTEMPT = 8
STUCK_READS = 3
DEFAULT_MAX_TOKENS = 2_000_000
DEFAULT_MAX_DOLLARS = 5.0
STATE_FILE = "state.json"
CONTEXT_CHARS = 150_000  # tool results kept in the history before old ones are cleared
KEEP_RESULTS = 3  # the most recent tool turns, never cleared
CLEARED = "[cleared to keep the context small; call the tool again if you need this]"


@dataclass
class State:
    """Everything needed to continue a run. Written to state.json after every step."""

    repo: str
    run_dir: str
    command: str  # "plan" or "run"
    provider: str
    model: str
    max_tokens: int
    max_dollars: float
    stage: str = "understand"  # understand -> run -> (run only: exec -> suggest -> verify) -> done
    messages: list[Message] = field(default_factory=list)
    steps: int = 0  # model steps in the current loop
    attempts: int = 0
    errors: list[str] = field(default_factory=list)
    reads: dict[str, int] = field(default_factory=dict)
    plan_yaml: str | None = None
    tokens: int = 0
    dollars: float = 0.0
    unpriced: bool = False  # some call's price wasn't known, so `dollars` is a lower bound
    limit_hit: str | None = None
    verify: bool = False  # `run --verify`: verify each suggestion after the suggest stage
    suggest_model: str | None = None  # `run --suggest-model`: suggest and refine with this model
    exit_code: int = 0  # exec's, kept through the suggest stage
    finding: int = 0  # suggest: index of the current finding
    proposed: list[str] = field(default_factory=list)  # suggest: diffs of the current finding
    suggestions: list[dict[str, Any]] = field(default_factory=list)
    no_fix: list[dict[str, str]] = field(default_factory=list)
    dropped: int = 0

    def save(self) -> None:
        path = Path(self.run_dir) / STATE_FILE
        path.write_text(json.dumps(asdict(self), indent=1))

    @classmethod
    def load(cls, run_dir: Path) -> "State":
        path = run_dir / STATE_FILE
        if not path.is_file():
            raise PlanError(f"{run_dir} has no {STATE_FILE} to resume from")
        return cls(**json.loads(path.read_text()))

    def agent_info(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "tokens": self.tokens,
            "dollars": None if self.unpriced else round(self.dollars, 4),
            "limit_hit": self.limit_hit,
            "suggest_model": self.suggest_model,
        }


class Stop(Exception):
    """A loop ended without success. The message is the reason, for the report."""


@dataclass
class Budget:
    state: State
    deadline: float  # time.time() value

    def charge(self, reply: Reply) -> None:
        self.state.tokens += reply.input_tokens + reply.output_tokens
        if reply.dollars is None:
            self.state.unpriced = True
        else:
            self.state.dollars += reply.dollars

    def check(self) -> None:
        state = self.state
        if state.tokens >= state.max_tokens:
            limit = f"token cap ({state.max_tokens:,} tokens)"
        elif state.dollars >= state.max_dollars:  # a lower bound when some call is unpriced
            limit = f"dollar cap (${state.max_dollars:.2f})"
        elif time.time() >= self.deadline:
            limit = "wall-clock limit"
        else:
            return
        state.limit_hit = limit
        raise Stop(f"stopped by the {limit}")


@dataclass
class Harness:
    llm: LLM
    state: State
    ctx: ToolContext
    budget: Budget
    trace: Callable[..., None]

    def say(self, text: str) -> None:
        """Add a user message, merging with a user message that is already last."""
        messages = self.state.messages
        if messages and messages[-1]["role"] == "user":
            messages[-1] = {"role": "user", "text": messages[-1]["text"] + "\n\n" + text}
        else:
            messages.append({"role": "user", "text": text})

    def step(self, allowed: list[str], nudge: str, system: str = prompts.SYSTEM) -> None:
        """One model call and its tool calls, then a checkpoint."""
        self.budget.check()
        state = self.state
        freed = compact(state.messages)
        if freed:
            self.trace("compact", freed=freed)
        reply = self.llm.complete(system, state.messages, tools.specs(allowed))
        self.budget.charge(reply)
        message = reply.as_message()
        self.trace(
            "model",
            provider=self.llm.provider,
            model=self.llm.model,
            tokens_in=reply.input_tokens,
            tokens_out=reply.output_tokens,
            stop=reply.stop,
            reply={k: v for k, v in message.items() if k != "raw"},
        )
        state.messages.append(message)
        if reply.tool_calls:
            results = []
            for call in reply.tool_calls:
                output, ok = tools.call(self.ctx, allowed, call["name"], call["args"])
                self.trace("tool", name=call["name"], args=call["args"], ok=ok, result=output[:500])
                results.append({"id": call["id"], "name": call["name"], "content": output})
            state.messages.append({"role": "tool", "results": results})
        else:
            self.say(nudge)
        state.steps += 1
        state.reads = dict(self.ctx.reads)
        state.save()


def compact(messages: list[Message]) -> int:
    """Clear tool results older than the last KEEP_RESULTS tool turns once all tool results pass
    CONTEXT_CHARS. Everything old goes at once, so the prompt cache misses once per compaction,
    not on every step. Returns the characters freed."""
    turns = [m for m in messages if m["role"] == "tool"]
    if sum(len(r["content"]) for m in turns for r in m["results"]) <= CONTEXT_CHARS:
        return 0
    freed = 0
    for m in turns[:-KEEP_RESULTS]:
        for r in m["results"]:
            if len(r["content"]) > len(CLEARED):
                freed += len(r["content"]) - len(CLEARED)
                r["content"] = CLEARED
    return freed


def understand(h: Harness) -> None:
    """Read the repo until the model submits a valid plan. Raises Stop otherwise."""
    state = h.state
    if not state.messages:
        listing, _ = tools.call(h.ctx, ["list_files"], "list_files", {})
        repo_name = Path(state.repo).name
        state.messages = [{"role": "user", "text": prompts.understand_first(repo_name, listing)}]
    while state.steps < UNDERSTAND_STEPS:
        h.step(tools.UNDERSTAND_TOOLS, prompts.UNDERSTAND_NUDGE)
        if h.ctx.plan_yaml is not None:
            state.plan_yaml = h.ctx.plan_yaml
            h.trace("plan", accepted=True)
            return
        stuck = [path for path, count in h.ctx.reads.items() if count >= STUCK_READS]
        if stuck:
            raise Stop(f"stuck: read {stuck[0]} {STUCK_READS} times without submitting a plan")
    raise Stop(f"no valid plan after {UNDERSTAND_STEPS} steps")


Attempt = Callable[..., Any]  # (plan, workspace, project, trace) -> context manager


@contextmanager
def docker_attempt(plan: Any, workspace: Path, project: str, trace: Any) -> Iterator[tuple]:
    """Start the stack for one attempt. Yields (error or None, log tail, stack, gateway prober);
    the stack is torn down when the block ends."""
    stack = prober = toxiproxy = None
    try:
        try:
            stack, wirings = engine.prepare_stack(plan, workspace, project)
            prober, toxiproxy, baseline = engine.bring_up(stack, plan, trace, wirings, workspace)
            error = None if baseline is not None else engine.never_healthy(plan)
        except PlanError as exc:
            error = f"the plan doesn't fit the compose file: {exc}"
        except ComposeError as exc:
            error = str(exc)
        logs = stack.logs(tail=40) if stack is not None and error else ""
        yield error, logs, stack, prober
    finally:
        if prober is not None:
            prober.client.close()
        if toxiproxy is not None:
            toxiproxy.close()
        if stack is not None:
            trace("down", project=project)
            stack.down()


def _masked(error: str) -> str:
    """The error with ids, numbers and timestamps hidden, to compare attempts."""
    return re.sub(r"[0-9a-f]{12,}|\d+", "#", error)


def run_loop(h: Harness, attempt: Attempt = docker_attempt) -> None:
    """Start the stack with the plan; between failed attempts the model may fix things."""
    state = h.state
    run_dir = Path(state.run_dir)
    workspace = run_dir / WORKSPACE
    while state.attempts < MAX_ATTEMPTS:
        state.attempts += 1
        state.save()
        plan = parse_plan(yaml.safe_load(state.plan_yaml or ""))
        project = f"chaos-score-{run_dir.name}"
        with attempt(plan, workspace, project, h.trace) as (error, logs, stack, gateway):
            h.trace("attempt", number=state.attempts, error=error)
            if error is None:
                return
            state.errors.append(error)
            state.save()
            if len(state.errors) >= 2 and _masked(state.errors[-1]) == _masked(state.errors[-2]):
                raise Stop(f"could not run: the same error twice in a row: {error}")
            if state.attempts >= MAX_ATTEMPTS:
                break
            h.ctx.stack, h.ctx.gateway, h.ctx.next_attempt = stack, gateway, False
            h.say(prompts.attempt_failed(state.attempts, MAX_ATTEMPTS, error, logs))
            try:
                for _ in range(STEPS_PER_ATTEMPT):
                    h.step(tools.RUN_TOOLS, prompts.RUN_NUDGE)
                    if h.ctx.plan_yaml is not None:
                        state.plan_yaml = h.ctx.plan_yaml
                    if h.ctx.next_attempt:
                        break
            finally:
                h.ctx.stack = h.ctx.gateway = None
    raise Stop(f"could not run after {MAX_ATTEMPTS} attempts: {state.errors[-1]}")


def _write_failure(state: State, reason: str) -> Path:
    run_dir = Path(state.run_dir)
    result = report.build_result(
        repo=Path(state.repo).name,
        run_dir=run_dir,
        started=_started(run_dir),
        finished=datetime.now(),
        planned=0,
        checks=[],
        status=report.COULD_NOT_RUN,
        reason=reason,
        agent=state.agent_info(),
    )
    (run_dir / engine.RESULT_FILE).write_text(json.dumps(result, indent=2) + "\n")
    report_path = run_dir / engine.REPORT_FILE
    events = engine.read_trace(run_dir / engine.TRACE_FILE)
    report_path.write_text(report.render_markdown(result, events))
    print(report.summary(result, report_path))
    return report_path


def _minutes_left(deadline: float) -> float:
    return max(1.0, (deadline - time.time()) / 60)


def _started(run_dir: Path) -> datetime:
    events = engine.read_trace(run_dir / engine.TRACE_FILE)
    return datetime.fromisoformat(events[0]["t"]) if events else datetime.now()


def verify_all(h: Harness, deadline: float) -> None:
    """Verify every suggestion; one that falls short goes back to the model (suggest.refine),
    and its revision is verified in turn. A budget stop ends refining, not verifying."""
    run_dir = Path(h.state.run_dir)
    refining = True
    for rank in [s["rank"] for s in suggest.load_result(run_dir)["suggestions"]]:
        while True:
            suggestions = suggest.load_result(run_dir)["suggestions"]
            entry = next(s for s in suggestions if s["rank"] == rank)
            if entry["verified"] is None:
                try:
                    verify.verify(
                        run_dir, run_dir / entry["diff_file"], None, _minutes_left(deadline)
                    )
                except (PlanError, ComposeError) as exc:  # one bad patch mustn't stop the rest
                    print(f"Could not verify suggestion {rank}: {exc}")
                    break
                continue
            if not refining or not suggest.short_of(entry):
                break
            try:
                if not suggest.refine(h, rank):
                    break
            except Stop:
                refining = False
                break


def drive(
    state: State,
    llm: LLM,
    timeout_minutes: float,
    attempt: Attempt = docker_attempt,
    suggest_llm: LLM | None = None,
) -> int:
    """Continue `state` from its stage to the end. Returns the exit code."""
    run_dir = Path(state.run_dir)
    workspace = run_dir / WORKSPACE
    trace = engine.Trace(run_dir / engine.TRACE_FILE)
    deadline = time.time() + timeout_minutes * 60
    ctx = ToolContext(
        workspace=workspace,
        check_plan=lambda plan: engine.check_plan(plan, workspace),
        reads=Counter(state.reads),
    )
    h = Harness(llm, state, ctx, Budget(state, deadline), trace)
    try:
        if state.stage == "understand":
            understand(h)
            state.stage, state.steps = "run", 0
            state.save()
        if state.stage == "run":
            run_loop(h, attempt)
            (run_dir / PLAN_FILE).write_text(state.plan_yaml or "")
            state.stage = "exec" if state.command == "run" else "done"
            state.save()
    except Stop as stop:
        state.save()
        _write_failure(state, str(stop))
        return 1
    except LLMError as exc:
        state.save()
        print(f"The model API failed: {exc}\nContinue with: chaos-score resume {run_dir}")
        return 1

    if state.stage == "exec":
        outcome = engine.execute(
            Path(state.repo), run_dir / PLAN_FILE, _minutes_left(deadline), agent=state.agent_info()
        )
        state.exit_code = outcome.exit_code
        found = outcome.result["status"] == report.COMPLETED and suggest.findings(outcome.result)
        state.stage = "suggest" if found else "done"
        state.messages, state.steps = [], 0  # each finding starts its own conversation
        state.save()
    h.llm = suggest_llm or llm  # suggest and refine may use their own model
    if state.stage == "suggest":
        try:
            suggest.suggest(h)
        except Stop:
            pass  # a budget ran out: keep the suggestions found so far
        except LLMError as exc:
            state.save()
            print(f"The model API failed: {exc}\nContinue with: chaos-score resume {run_dir}")
            return 1
        suggest.finish(run_dir, state.suggestions, state.no_fix, state.dropped, state.agent_info())
        state.stage = "verify" if state.verify and state.suggestions else "done"
        state.save()
    if state.stage == "verify":
        try:
            verify_all(h, deadline)
        except LLMError as exc:
            state.save()
            print(f"The model API failed: {exc}\nContinue with: chaos-score resume {run_dir}")
            return 1
        result = suggest.load_result(run_dir)
        result["agent"] = state.agent_info()  # refining spent tokens after finish() wrote it
        suggest.write_result(run_dir, result)
        state.stage = "done"
        state.save()
    if state.command == "run":
        result = json.loads((run_dir / engine.RESULT_FILE).read_text())
        print(report.summary(result, run_dir / engine.REPORT_FILE))
        return state.exit_code

    print(f"Plan written: {run_dir / PLAN_FILE}")
    print(report.agent_line(state.agent_info()))
    print(f"Next: chaos-score exec {state.repo} --plan {run_dir / PLAN_FILE}")
    return 0


def new_state(
    repo: Path,
    command: str,
    llm: LLM,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    max_dollars: float = DEFAULT_MAX_DOLLARS,
    verify: bool = False,
    suggest_model: str | None = None,
) -> State:
    """A new run dir with a workspace copy and its first checkpoint."""
    repo = repo.resolve()
    if not repo.is_dir():
        raise PlanError(f"{repo} is not a directory")
    sandbox.check_compose_version(repo)
    run_dir = new_run_dir(slug(repo.name))
    copy_repo(repo, run_dir)
    state = State(
        repo=str(repo),
        run_dir=str(run_dir),
        command=command,
        provider=llm.provider,
        model=llm.model,
        max_tokens=max_tokens,
        max_dollars=max_dollars,
        verify=verify,
        suggest_model=suggest_model,
    )
    state.save()
    print(f"Run dir: {run_dir}")
    return state


def start(
    repo: Path,
    command: str,
    llm: LLM,
    timeout_minutes: float = 20,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    max_dollars: float = DEFAULT_MAX_DOLLARS,
    attempt: Attempt = docker_attempt,
    verify: bool = False,
    suggest_llm: LLM | None = None,
) -> int:
    """`plan` or `run`: a new run dir, then drive it."""
    model = suggest_llm.model if suggest_llm else None
    state = new_state(repo, command, llm, max_tokens, max_dollars, verify, model)
    return drive(state, llm, timeout_minutes, attempt, suggest_llm)


def resume(
    run_dir: Path,
    choose: Callable[[str, str], LLM],
    timeout_minutes: float = 20,
    max_tokens: int | None = None,
    max_dollars: float | None = None,
) -> int:
    """Continue from state.json. A fresh process gets a fresh wall clock; the caps can be raised."""
    state = State.load(run_dir)
    if state.stage == "done":
        print(f"{run_dir} is already finished.")
        return 0
    state.limit_hit = None
    state.max_tokens = max_tokens or state.max_tokens
    state.max_dollars = max_dollars or state.max_dollars
    print(f"Resuming {run_dir} at the {state.stage} stage")
    suggest_llm = choose(state.provider, state.suggest_model) if state.suggest_model else None
    llm = choose(state.provider, state.model)
    return drive(state, llm, timeout_minutes, suggest_llm=suggest_llm)
