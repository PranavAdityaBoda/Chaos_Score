"""Thresholds, weights and the score. The only place a number becomes a grade; no LLM involved."""

from dataclasses import dataclass, field, replace
from enum import StrEnum


class Outcome(StrEnum):
    PASS = "pass"
    PARTIAL = "partial"
    FAIL = "fail"
    NOT_TESTED = "not tested"


VALUE = {Outcome.PASS: 1.0, Outcome.PARTIAL: 0.5, Outcome.FAIL: 0.0}

# key -> (title, weight). Order is the report order.
CATEGORIES: dict[str, tuple[str, int]] = {
    "recovery": ("Recovery", 25),
    "dependencies": ("Dependency failures", 25),
    "input": ("Input handling", 15),
    "load": ("Load", 15),
    "startup": ("Startup and config", 10),
    "data": ("Data integrity", 10),
}

# The separate security score, from the `security` experiment. Same rules, its own 100.
SECURITY: dict[str, tuple[str, int]] = {
    "secrets": ("Secrets", 25),
    "injection": ("Injection and leaks", 30),
    "access": ("Access control", 25),
    "abuse": ("Abuse limits", 20),
}

# The frontend score, from the `frontend` experiment: a website driven in a headless browser.
FRONTEND: dict[str, tuple[str, int]] = {
    "ui_errors": ("Error handling", 40),
    "ui_recovery": ("Recovery", 20),
    "ui_speed": ("Speed", 20),
    "ui_security": ("Security", 20),
}

# (pass at or below, partial at or below). Anything above, or no measurement, fails.
# In seconds:
RECOVERY = (30.0, 120.0)
BOUNDED_RESPONSE = (5.0, 15.0)
LATENCY_ANSWER = (2.0, 5.0)
BOUNDED_SHARE = 0.9  # dep-latency: giving up before 90% of the injected delay is bounded too
RESET_RECOVERY = (10.0, 30.0)
FAIL_FAST = (10.0, 30.0)
# As a fraction of requests:
BAD_INPUT_ERRORS = (0.0, 0.05)
LOAD_ERRORS = (0.01, 0.05)
DRAIN_ERRORS = (0.0, 0.1)  # requests in flight at SIGTERM that failed
PAGE_VISIBLE = (3.0, 10.0)  # frontend: seconds until a page shows text
# Counts of LLM calls, from the stub's request log:
LLM_CALLS_PER_REQUEST = (4.0, 10.0)  # llm-faults: per app request while the API answers 429
TOOL_LOOP_CALLS = (10.0, 25.0)  # llm-faults: for one app request while every reply is a tool call


def grade(seconds: float | None, limits: tuple[float, float]) -> Outcome:
    if seconds is None:
        return Outcome.FAIL
    pass_at, partial_at = limits
    if seconds <= pass_at:
        return Outcome.PASS
    if seconds <= partial_at:
        return Outcome.PARTIAL
    return Outcome.FAIL


def describe(limits: tuple[float, float]) -> str:
    return f"pass <= {limits[0]:g} s, partial <= {limits[1]:g} s"


def describe_rate(limits: tuple[float, float]) -> str:
    return f"pass <= {limits[0]:.0%}, partial <= {limits[1]:.0%}"


@dataclass
class Check:
    experiment: str
    name: str
    category: str
    outcome: Outcome
    measurement: str
    threshold: str = ""
    evidence: list[str] = field(default_factory=list)
    flaky: bool = False


@dataclass
class CategoryScore:
    key: str
    title: str
    weight: int
    earned: float | None  # None when no check in the category was tested
    main_finding: Check | None


@dataclass
class Score:
    score: int | None
    coverage: int
    categories: list[CategoryScore]
    exact: float | None = None  # the score before rounding, for points at stake and gains

    def category(self, key: str) -> CategoryScore:
        return next(c for c in self.categories if c.key == key)


def score(checks: list[Check], categories_used: dict[str, tuple[str, int]] = CATEGORIES) -> Score:
    """earned / testable x 100, with coverage measured against every category of the set
    (the six resilience categories by default, or SECURITY or FRONTEND)."""
    categories = []
    for key, (title, weight) in categories_used.items():
        tested = [c for c in checks if c.category == key and c.outcome is not Outcome.NOT_TESTED]
        if not tested:
            categories.append(CategoryScore(key, title, weight, None, None))
            continue
        earned = weight * sum(VALUE[c.outcome] for c in tested) / len(tested)
        worst = min(tested, key=lambda c: VALUE[c.outcome])
        finding = worst if worst.outcome is not Outcome.PASS else None
        categories.append(CategoryScore(key, title, weight, earned, finding))

    testable = sum(c.weight for c in categories if c.earned is not None)
    if testable == 0:
        return Score(None, 0, categories)
    earned = sum(c.earned for c in categories if c.earned is not None)
    exact = earned / testable * 100
    return Score(round(exact), testable, categories, exact)


def checks_from_result(result: dict) -> list[Check]:
    """The checks of a result.json, startup check included, as scored."""
    return [
        Check(**{**c, "outcome": Outcome(c["outcome"])})
        for experiment in result["experiments"]
        for c in experiment["checks"]
    ] + [Check(**{**c, "outcome": Outcome(c["outcome"])}) for c in result.get("startup", [])]


def gain(before: list[Check], after: list[Check]) -> float:
    """How much the resilience, security and frontend scores rise together (exact, unrounded)."""
    total = 0.0
    for categories in (CATEGORIES, SECURITY, FRONTEND):
        old, new = score(before, categories).exact, score(after, categories).exact
        if old is not None and new is not None:
            total += new - old
    return total


def points_at_stake(checks: list[Check], labels: set[str]) -> float:
    """How much the scores rise if every check of these experiments passed. Exact, 1 decimal.

    An experiment counts towards one score, so this is points of that score."""
    passed = [
        replace(c, outcome=Outcome.PASS)
        if c.experiment in labels and c.outcome is not Outcome.NOT_TESTED
        else c
        for c in checks
    ]
    return round(gain(checks, passed), 1)
