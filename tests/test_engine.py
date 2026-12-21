"""The experiment loop, with fakes standing in for Docker, Toxiproxy and the app."""

import time

from chaos_score.engine import run_experiments
from chaos_score.experiments import Context
from chaos_score.plan import parse_plan
from chaos_score.probes import ProbeResult
from chaos_score.scoring import Check, Outcome

PLAN = parse_plan(
    {
        "repo": "notes",
        "app": "web",
        "port": 8000,
        "experiments": ["crash-restart", "crash-restart"],
    }
)


class FakeProber:
    def __init__(self, steady_results: list[bool]):
        self.steady_results = steady_results  # one entry per steady() call, then always steady

    def steady(self, paths, limit):
        ok = self.steady_results.pop(0) if self.steady_results else True
        return [ProbeResult(p, 200, 0.01) for p in paths] if ok else None

    def get(self, path):
        return ProbeResult(path, 503, 0.01)


class FakeStack:
    def __init__(self):
        self.restarts = 0

    def restart(self):
        self.restarts += 1

    def logs(self, service, tail=10):
        return "panic: ring is empty"


class FakeToxiproxy:
    def __init__(self):
        self.resets = 0

    def reset(self):
        self.resets += 1


def context(steady_results: list[bool]) -> Context:
    return Context(
        plan=PLAN,
        stack=FakeStack(),
        toxiproxy=FakeToxiproxy(),
        prober=FakeProber(steady_results),
        wirings={},
        trace=lambda event, **details: None,
    )


def passing(ctx, experiment):
    return [Check(experiment.label, "recovery time", "recovery", Outcome.PASS, "1 s")]


def failing(ctx, experiment):
    raise RuntimeError("toxiproxy exploded")


NAMES = {"recovery time": "recovery"}


def test_every_experiment_runs_twice_and_toxics_are_reset_after_each_run():
    ctx = context([True] * 4)

    checks, hit = run_experiments(ctx, time.monotonic() + 60, {"crash-restart": (passing, NAMES)})

    assert [c.outcome for c in checks] == [Outcome.PASS, Outcome.PASS]
    assert not any(c.flaky for c in checks)
    assert ctx.toxiproxy.resets == 4
    assert hit is False


def sequence(*outcomes: Outcome):
    """A run function returning the given outcomes on successive calls."""
    remaining = list(outcomes)

    def run(ctx, experiment):
        return [Check(experiment.label, "recovery time", "recovery", remaining.pop(0), "m")]

    return run


def test_disagreeing_runs_get_a_third_run_that_decides_and_are_marked_flaky():
    ctx = context([True] * 6)
    run = sequence(Outcome.PASS, Outcome.FAIL, Outcome.FAIL, Outcome.PASS, Outcome.PASS)

    checks, _ = run_experiments(ctx, time.monotonic() + 60, {"crash-restart": (run, NAMES)})

    assert [(c.outcome, c.flaky) for c in checks] == [(Outcome.FAIL, True), (Outcome.PASS, False)]


def test_an_experiment_that_is_not_tested_is_not_repeated():
    ctx = context([True, True])
    run = sequence(Outcome.NOT_TESTED, Outcome.NOT_TESTED)

    checks, _ = run_experiments(ctx, time.monotonic() + 60, {"crash-restart": (run, NAMES)})

    assert [c.outcome for c in checks] == [Outcome.NOT_TESTED, Outcome.NOT_TESTED]


def test_the_wall_clock_skips_repeats_and_keeps_the_first_run():
    ctx = context([True])

    def slow_pass(ctx, experiment):
        time.sleep(0.2)
        return passing(ctx, experiment)

    checks, hit = run_experiments(
        ctx, time.monotonic() + 0.1, {"crash-restart": (slow_pass, NAMES)}
    )

    assert checks[0].outcome is Outcome.PASS
    assert checks[1].outcome is Outcome.NOT_TESTED
    assert hit is True


def test_an_experiment_error_is_not_tested_and_the_run_continues():
    ctx = context([True] * 3)
    calls = iter([failing, passing, passing])

    checks, _ = run_experiments(
        ctx,
        time.monotonic() + 60,
        {"crash-restart": (lambda c, e: next(calls)(c, e), NAMES)},
    )

    assert checks[0].outcome is Outcome.NOT_TESTED
    assert "toxiproxy exploded" in checks[0].measurement
    assert checks[1].outcome is Outcome.PASS
    assert ctx.toxiproxy.resets == 3


def test_wall_clock_marks_remaining_experiments_not_tested():
    ctx = context([])

    checks, hit = run_experiments(ctx, time.monotonic() - 1, {"crash-restart": (passing, NAMES)})

    assert hit is True
    assert all(c.outcome is Outcome.NOT_TESTED for c in checks)
    assert "wall-clock" in checks[0].measurement


def test_failed_steady_state_restarts_the_stack_once_then_runs():
    ctx = context([False, True] + [True] * 3)

    checks, _ = run_experiments(ctx, time.monotonic() + 60, {"crash-restart": (passing, NAMES)})

    assert ctx.stack.restarts == 1
    assert [c.outcome for c in checks] == [Outcome.PASS, Outcome.PASS]


def test_steady_state_that_never_returns_is_not_tested():
    ctx = context([False, False, True, True])

    checks, _ = run_experiments(ctx, time.monotonic() + 60, {"crash-restart": (passing, NAMES)})

    assert checks[0].outcome is Outcome.NOT_TESTED
    assert "steady state" in checks[0].measurement
    assert checks[1].outcome is Outcome.PASS


def test_lasting_damage_fails_the_experiment_and_restarts_the_stack():
    # (before, after) for runs 1 to 3: broken, fine, broken. The third run decides.
    ctx = context([True, False, True, True, True, False])
    plan = PLAN.model_copy(update={"experiments": PLAN.experiments[:1]})
    ctx.plan = plan

    checks, _ = run_experiments(ctx, time.monotonic() + 60, {"crash-restart": (passing, NAMES)})

    damage = [c for c in checks if c.name == "healthy after the experiment"]
    assert damage and damage[0].outcome is Outcome.FAIL and damage[0].category == "recovery"
    assert "log: panic: ring is empty" in damage[0].evidence
    assert ctx.stack.restarts == 2
    assert all(c.flaky for c in checks)


def test_run_once_experiments_are_not_repeated():
    plan = parse_plan({"repo": "notes", "app": "web", "port": 8000, "experiments": ["bad-input"]})
    ctx = context([])
    ctx.plan = plan
    calls = []

    def run(ctx, experiment):
        calls.append(1)
        return [Check(experiment.label, "no 5xx on invalid input", "input", Outcome.PASS, "m")]

    checks, _ = run_experiments(ctx, time.monotonic() + 60, {"bad-input": (run, NAMES)})

    assert len(calls) == 1 and len(checks) == 1
