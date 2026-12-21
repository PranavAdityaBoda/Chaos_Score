import pytest

from chaos_score.scoring import (
    BOUNDED_RESPONSE,
    LATENCY_ANSWER,
    RECOVERY,
    Check,
    Outcome,
    grade,
    score,
)


def check(category: str, outcome: Outcome, name: str = "c") -> Check:
    return Check(experiment="exp", name=name, category=category, outcome=outcome, measurement="m")


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0.0, Outcome.PASS),
        (30.0, Outcome.PASS),
        (30.1, Outcome.PARTIAL),
        (120.0, Outcome.PARTIAL),
        (120.1, Outcome.FAIL),
        (None, Outcome.FAIL),
    ],
)
def test_recovery_thresholds(seconds, expected):
    assert grade(seconds, RECOVERY) is expected


def test_bounded_response_thresholds():
    assert grade(5.0, BOUNDED_RESPONSE) is Outcome.PASS
    assert grade(15.0, BOUNDED_RESPONSE) is Outcome.PARTIAL
    assert grade(15.01, BOUNDED_RESPONSE) is Outcome.FAIL


def test_latency_answer_thresholds():
    assert grade(2.0, LATENCY_ANSWER) is Outcome.PASS
    assert grade(5.0, LATENCY_ANSWER) is Outcome.PARTIAL
    assert grade(5.01, LATENCY_ANSWER) is Outcome.FAIL


def test_not_tested_checks_leave_the_denominator():
    result = score(
        [
            check("recovery", Outcome.PASS),
            check("dependencies", Outcome.NOT_TESTED),
        ]
    )

    assert result.score == 100
    assert result.coverage == 25


def test_category_earns_weight_times_mean_outcome():
    result = score([check("dependencies", Outcome.PASS), check("dependencies", Outcome.PARTIAL)])

    deps = result.category("dependencies")
    assert deps.earned == pytest.approx(18.75)
    assert result.score == 75


def test_no_tested_checks_gives_no_score():
    result = score([check("recovery", Outcome.NOT_TESTED)])

    assert result.score is None
    assert result.coverage == 0


def test_resilient_fixture_expectation():
    checks = [
        check("recovery", Outcome.PASS),
        check("data", Outcome.PASS),
        *[check("dependencies", Outcome.PASS) for _ in range(4)],
        check("startup", Outcome.PASS),
    ]

    result = score(checks)

    assert (result.score, result.coverage) == (100, 70)


def test_fragile_fixture_expectation():
    checks = [
        check("recovery", Outcome.PASS),
        check("data", Outcome.FAIL),
        check("dependencies", Outcome.FAIL),
        check("dependencies", Outcome.PASS),
        check("dependencies", Outcome.FAIL),
        check("dependencies", Outcome.FAIL),
        check("startup", Outcome.PASS),
    ]

    result = score(checks)

    assert (result.score, result.coverage) == (59, 70)


def test_main_finding_is_the_worst_check_in_the_category():
    result = score(
        [
            Check("dep-down (redis)", "response", "dependencies", Outcome.PASS, "0.4 s"),
            Check("dep-latency (redis)", "health", "dependencies", Outcome.FAIL, "6.1 s"),
        ]
    )

    assert result.category("dependencies").main_finding.measurement == "6.1 s"


def test_categories_without_failures_have_no_main_finding():
    result = score([check("recovery", Outcome.PASS)])

    assert result.category("recovery").main_finding is None
