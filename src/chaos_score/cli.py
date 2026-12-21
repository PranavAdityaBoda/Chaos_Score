"""Command line entry point: `chaos-score plan | run | resume | exec | verify | eval |
export-trace | review | clean`."""

import argparse
import json
import os
import sys
from pathlib import Path

import httpx

from chaos_score import (
    __version__,
    agent,
    engine,
    evals,
    llm,
    otlp,
    report,
    review,
    sandbox,
    verify,
    workspace,
)
from chaos_score.llm import LLMError
from chaos_score.plan import PlanError
from chaos_score.sandbox import ComposeError

EXIT_OK, EXIT_COULD_NOT_RUN, EXIT_USAGE, EXIT_BELOW = 0, 1, 2, 3


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chaos-score",
        description="Run a repo in Docker, break it on purpose and score how well it holds up.",
    )
    parser.add_argument("--version", action="version", version=f"chaos-score {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("exec", help="run a plan deterministically (no LLM, no API key)")
    run.add_argument("path", type=Path, help="the repo to test (it is copied, never modified)")
    run.add_argument("--plan", type=Path, required=True, help="the chaos-plan.yaml to run")
    run.add_argument(
        "--timeout", type=float, default=20, metavar="MINUTES", help="wall-clock cap (default 20)"
    )
    run.add_argument(
        "--fail-under",
        type=int,
        metavar="SCORE",
        help="exit 3 when the resilience score is below SCORE (for CI)",
    )
    run.add_argument("--json", action="store_true", help="print result.json, not the summary")

    plan = commands.add_parser("plan", help="let a model read the repo and write a plan")
    plan.add_argument("path", type=Path, help="the repo to test (it is copied, never modified)")
    plan.add_argument(
        "--skeleton", action="store_true", help="write an empty plan template instead (no LLM)"
    )
    _agent_options(plan)

    full = commands.add_parser("run", help="plan with a model, exec the plan, suggest fixes")
    full.add_argument("path", type=Path, help="the repo to test (it is copied, never modified)")
    full.add_argument(
        "--verify",
        action="store_true",
        help="measure each suggestion's real gain and revise those that fall short (slower)",
    )
    full.add_argument(
        "--suggest-model", help="a model of the same provider for suggestions (CHAOS_SUGGEST_MODEL)"
    )
    _agent_options(full)

    check = commands.add_parser("verify", help="measure a patch's real gain (no LLM)")
    check.add_argument("run_dir", type=Path, help="a completed run dir")
    check.add_argument("--patch", type=Path, required=True, help="the unified diff to apply")
    check.add_argument(
        "--experiments",
        help="comma-separated experiment labels to rerun (default: the suggestion's targets, "
        "or every experiment)",
    )
    check.add_argument("--timeout", type=float, default=20, metavar="MINUTES")

    again = commands.add_parser("resume", help="continue an interrupted plan or run")
    again.add_argument("run_dir", type=Path, help="the run dir printed when it started")
    again.add_argument("--timeout", type=float, default=20, metavar="MINUTES")
    again.add_argument("--max-tokens", type=int, help="raise the token cap")
    again.add_argument("--max-dollars", type=float, help="raise the dollar cap")

    scorecard = commands.add_parser("eval", help="run the agent on a corpus and score the agent")
    scorecard.add_argument("corpus", type=Path, help="a corpus YAML file, e.g. evals/corpus.yaml")
    _agent_options(scorecard)  # the caps apply to each case

    export = commands.add_parser("export-trace", help="send a run's trace as OpenTelemetry spans")
    export.add_argument("run_dir", type=Path, help="a run dir")
    export.add_argument(
        "--endpoint",
        default=otlp.DEFAULT_ENDPOINT,
        help=f"OTLP HTTP endpoint (default {otlp.DEFAULT_ENDPOINT})",
    )

    static = commands.add_parser("review", help="static review of a repo that can't run (no LLM)")
    static.add_argument("path", type=Path, help="the repo to review (read only)")
    commands.add_parser("clean", help="remove leftover chaos-score containers, networks, volumes")
    return parser


def _agent_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--provider", choices=list(llm.PROVIDERS), help="default: the first whose key is set"
    )
    parser.add_argument("--model", help="default: CHAOS_MODEL or the provider's default")
    parser.add_argument(
        "--timeout", type=float, default=20, metavar="MINUTES", help="wall-clock cap (default 20)"
    )
    parser.add_argument("--max-tokens", type=int, default=agent.DEFAULT_MAX_TOKENS)
    parser.add_argument(
        "--max-dollars",
        type=float,
        default=agent.DEFAULT_MAX_DOLLARS,
        help=f"model spend cap (default {agent.DEFAULT_MAX_DOLLARS:g})",
    )


def _start(args: argparse.Namespace, command: str) -> int:
    suggest_model = None
    if command == "run":
        suggest_model = args.suggest_model or os.environ.get("CHAOS_SUGGEST_MODEL")
    try:
        chosen = llm.choose(args.provider, args.model)
        suggest_llm = llm.choose(chosen.provider, suggest_model) if suggest_model else None
    except LLMError as exc:
        print(f"chaos-score: {exc}", file=sys.stderr)
        return EXIT_USAGE
    return agent.start(
        args.path,
        command,
        chosen,
        args.timeout,
        args.max_tokens,
        args.max_dollars,
        verify=command == "run" and args.verify,
        suggest_llm=suggest_llm,
    )


def _run(args: argparse.Namespace) -> int:
    return _start(args, "run")


def _resume(args: argparse.Namespace) -> int:
    return agent.resume(args.run_dir, llm.choose, args.timeout, args.max_tokens, args.max_dollars)


def _verify(args: argparse.Namespace) -> int:
    targets = [t.strip() for t in args.experiments.split(",")] if args.experiments else None
    record = verify.verify(args.run_dir, args.patch, targets, args.timeout)
    return EXIT_OK if record["status"] == verify.MEASURED else EXIT_COULD_NOT_RUN


def _exec(args: argparse.Namespace) -> int:
    print(f"Running {args.plan} against {args.path}. This takes a few minutes.", file=sys.stderr)
    outcome = engine.execute(args.path, args.plan, timeout_minutes=args.timeout)
    result = outcome.result
    print(
        json.dumps(result, indent=2) if args.json else report.summary(result, outcome.report_path)
    )
    score = result["score"]
    below = args.fail_under is not None and (score is None or score < args.fail_under)
    if outcome.exit_code == EXIT_OK and below:
        print(f"chaos-score: resilience {score} is below {args.fail_under}", file=sys.stderr)
        return EXIT_BELOW
    return outcome.exit_code


def _plan(args: argparse.Namespace) -> int:
    if not args.skeleton:
        return _start(args, "plan")
    if not args.path.is_dir():
        raise PlanError(f"{args.path} is not a directory")
    print(workspace.create_skeleton(args.path.resolve()))
    return EXIT_OK


def _eval(args: argparse.Namespace) -> int:
    try:
        chosen = llm.choose(args.provider, args.model)
    except LLMError as exc:
        print(f"chaos-score: {exc}", file=sys.stderr)
        return EXIT_USAGE
    evals.run_eval(args.corpus, chosen, args.timeout, args.max_tokens, args.max_dollars)
    return EXIT_OK


def _export(args: argparse.Namespace) -> int:
    try:
        count = otlp.export(args.run_dir, args.endpoint)
    except httpx.HTTPError as exc:
        print(f"chaos-score: cannot send the trace to {args.endpoint}: {exc}", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    print(f"Sent {count} spans to {args.endpoint}")
    return EXIT_OK


def _review(args: argparse.Namespace) -> int:
    if not args.path.is_dir():
        raise PlanError(f"{args.path} is not a directory")
    findings = review.static_review(args.path.resolve())
    count = len(findings)
    print(f"Static review (not run, not scored): {count} finding{'s' * (count != 1)}")
    print("\n".join(f"  {line}" for line in findings))
    return EXIT_OK


def _clean(_: argparse.Namespace) -> int:
    removed = sandbox.clean()
    print("\n".join(removed) if removed else "Nothing to clean.")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    llm.load_dotenv(Path.cwd() / ".env")
    args = _parser().parse_args(argv)
    handlers = {
        "exec": _exec,
        "plan": _plan,
        "run": _run,
        "resume": _resume,
        "verify": _verify,
        "eval": _eval,
        "export-trace": _export,
        "review": _review,
        "clean": _clean,
    }
    try:
        return handlers[args.command](args)
    except PlanError as exc:
        print(f"chaos-score: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except ComposeError as exc:
        print(f"chaos-score: {exc}", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    except LLMError as exc:  # a provider chosen at resume time isn't configured
        print(f"chaos-score: {exc}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
