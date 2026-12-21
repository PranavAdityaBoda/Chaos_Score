"""result.json, chaos-report.md and the CLI summary. Rendering only; no grading happens here."""

import re
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from chaos_score import __version__
from chaos_score.scoring import SECURITY, VALUE, Check, Outcome, Score, points_at_stake, score

COMPLETED = "completed"
COULD_NOT_RUN = "could not run"
STARTUP_LABEL = "stack start"  # the startup check is scored but not listed as an experiment

# App log lines in evidence can carry credentials (an httpx log prints the full URL, api_key
# and all). Values after these names are masked before anything is written to disk.
SECRET = re.compile(
    r"(?i)((?:api[_-]?key|apikey|access[_-]?token|token|secret|password|passwd|pwd|auth)"
    r"[\"']?\s*[=:]\s*[\"']?)[^\s&\"',;]+"
    r"|(bearer\s+)[^\s\"',;]+"
)


def _mask(match: re.Match[str]) -> str:
    # "POST /login/access-token: no response" names a route, not a secret
    if ":" in (match.group(1) or "") and "/" in match.string[: match.start()].rpartition(" ")[2]:
        return match.group(0)
    return (match.group(1) or match.group(2)) + "[redacted]"


def redact(text: str) -> str:
    return SECRET.sub(_mask, text)


def _redacted(check: Check) -> dict[str, Any]:
    data = asdict(check)
    data["measurement"] = redact(data["measurement"])
    data["evidence"] = [redact(line) for line in data["evidence"]]
    return data


def _worst(checks: list[Check]) -> Outcome:
    tested = [c for c in checks if c.outcome is not Outcome.NOT_TESTED]
    if not tested:
        return Outcome.NOT_TESTED
    return min(tested, key=lambda c: VALUE[c.outcome]).outcome


def build_result(
    *,
    repo: str,
    run_dir: Path,
    started: datetime,
    finished: datetime,
    planned: int,
    checks: list[Check],
    status: str = COMPLETED,
    reason: str | None = None,
    logs: str | None = None,
    wall_clock_hit: bool = False,
    agent: dict[str, Any] | None = None,
) -> dict[str, Any]:
    groups: dict[str, list[Check]] = {}
    for check in checks:
        groups.setdefault(check.experiment, []).append(check)
    experiments = [
        {
            "experiment": label,
            "outcome": _worst(group),
            "flaky": any(c.flaky for c in group),
            "points_at_stake": points_at_stake(checks, {label}) if status == COMPLETED else 0.0,
            "checks": [_redacted(c) for c in group],
        }
        for label, group in groups.items()
        if label != STARTUP_LABEL
    ]

    total = score(checks) if status == COMPLETED else None
    probed = any(c.category in SECURITY for c in checks)
    security = score(checks, SECURITY) if status == COMPLETED and probed else None
    return {
        "chaos_score_version": __version__,
        "repo": repo,
        "run_dir": str(run_dir),
        "started": started.isoformat(timespec="seconds"),
        "finished": finished.isoformat(timespec="seconds"),
        "status": status,
        "reason": reason,
        "score": total.score if total else None,
        "coverage": total.coverage if total else 0,
        "experiments_planned": planned,
        "experiments_ran": sum(e["outcome"] is not Outcome.NOT_TESTED for e in experiments),
        "wall_clock_hit": wall_clock_hit,
        "categories": _categories(total),
        "security": None
        if security is None
        else {
            "score": security.score,
            "coverage": security.coverage,
            "categories": _categories(security),
        },
        "experiments": experiments,
        "startup": [_redacted(c) for c in groups.get(STARTUP_LABEL, [])],
        "logs": None if logs is None else redact(logs),
        "agent": agent,
    }


def _categories(total: Score | None) -> list[dict[str, Any]]:
    return [
        {
            "key": c.key,
            "title": c.title,
            "weight": c.weight,
            "earned": None if c.earned is None else round(c.earned, 2),
            "main_finding": _redacted(c.main_finding) if c.main_finding else None,
        }
        for c in (total.categories if total else [])
    ]


def _security_headline(security: dict[str, Any]) -> str:
    if security["score"] is None:
        return "Security: no score  (nothing could be tested)"
    return f"Security {security['score']}/100  (coverage {security['coverage']}%)"


def _headline(result: dict[str, Any]) -> str:
    ran = f"{result['experiments_ran']} of {result['experiments_planned']} experiments ran"
    if result["score"] is None:
        return f"Resilience: no score  (nothing could be tested, {ran})"
    return f"Resilience {result['score']}/100  (coverage {result['coverage']}%, {ran})"


def _finding(category: dict[str, Any]) -> str:
    finding = category["main_finding"]
    if category["earned"] is None:
        return "not tested"
    if finding is None:
        return ""
    return f"{finding['experiment']}: {finding['measurement']}"


def agent_line(agent: dict[str, Any] | None) -> str | None:
    """'Model: groq openai/gpt-oss-120b, 41,200 tokens, $0.02' plus the limit that stopped it."""
    if not agent:
        return None
    cost = "price unknown" if agent["dollars"] is None else f"${agent['dollars']:.2f}"
    line = f"Model: {agent['provider']} {agent['model']}, {agent['tokens']:,} tokens, {cost}"
    if agent.get("suggest_model"):
        line += f" (suggestions: {agent['suggest_model']})"
    if agent.get("limit_hit"):
        line += f". Stopped by the {agent['limit_hit']}"
    return line


def summary(result: dict[str, Any], report_path: Path) -> str:
    model = agent_line(result.get("agent"))
    if result["status"] == COULD_NOT_RUN:
        lines = [f"Could not run: {result['reason']}", *([model] if model else [])]
        return "\n".join([*lines, "", f"Report: {report_path}"])
    lines = [_headline(result), "", *_category_lines(result["categories"])]
    if result.get("security"):
        security = result["security"]
        lines += ["", _security_headline(security), "", *_category_lines(security["categories"])]
    flaky = [e["experiment"] for e in result["experiments"] if e["flaky"]]
    if flaky:
        lines += ["", f"Flaky (runs disagreed, a third run decided): {', '.join(flaky)}"]
    if result["wall_clock_hit"]:
        lines += ["", "Stopped early: the wall-clock limit was reached."]
    lines += _suggestion_lines(result)
    if model:
        lines += ["", model]
    lines += ["", f"Report: {report_path}"]
    return "\n".join(lines)


def _category_lines(categories: list[dict[str, Any]]) -> list[str]:
    lines = []
    for category in categories:
        earned = category["earned"]
        points = "   -  " if earned is None else f"{round(earned):>2}/{category['weight']:<3}"
        lines.append(f"  {category['title']:<20} {points}  {_finding(category)}".rstrip())
    return lines


def _gain(suggestion: dict[str, Any]) -> str:
    verified = suggestion.get("verified")
    gain = f"+{suggestion['points']:g}"
    revisions = len(suggestion.get("revisions") or [])
    if revisions:
        gain += f", {revisions} revision{'s' * (revisions > 1)}"
    if not verified:
        return gain
    if verified["status"] != "measured":
        return f"{gain} ({verified['status']})"
    return f"{gain} (measured {verified['measured']:+g})"


def _suggestion_lines(result: dict[str, Any]) -> list[str]:
    """The top three suggestions for the CLI summary."""
    suggestions = result.get("suggestions")
    if suggestions is None:
        return []
    if not suggestions:
        return ["", "No grounded suggestions."]
    lines = ["", "#  Gain                    Effort  Where                     Change"]
    for s in suggestions[:3]:
        where = f"{s['file']}:{s['line']}"
        lines.append(f"{s['rank']:<2} {_gain(s):<23} {s['effort']:<7} {where:<25} {s['title']}")
    if len(suggestions) > 3:
        lines.append(f"   ... {len(suggestions) - 3} more in the report")
    return lines


def _suggestions_markdown(result: dict[str, Any], run_dir: Path) -> list[str]:
    suggestions = result.get("suggestions")
    if suggestions is None:
        return []
    out = ["## Suggestions", ""]
    out.append(
        "Gain is the points at stake: how much the score rises if the targeted experiments "
        "pass. Measured gains come from `chaos-score verify`."
    )
    out.append("")
    if suggestions:
        out += ["| # | Gain | Effort | Where | Targets | Change |", "|---|---|---|---|---|---|"]
        for s in suggestions:
            out.append(
                f"| {s['rank']} | {_gain(s)} | {s['effort']} | `{s['file']}:{s['line']}` "
                f"| {', '.join(s['targets'])} | {s['title'].replace('|', '/')} |"
            )
        out.append("")
        for s in suggestions:
            out += [f"### {s['rank']}. {s['title']}", "", f"`{s['diff_file']}`", ""]
            diff_path = run_dir / s["diff_file"]
            if diff_path.is_file():
                out += ["```diff", diff_path.read_text().rstrip(), "```", ""]
    for item in result.get("no_fix") or []:
        out.append(f"- No fix for {item['finding']}: {item['reason']}")
    if result.get("dropped"):
        out.append(f"- {result['dropped']} proposals were dropped by the grounding checks.")
    if result.get("no_fix") or result.get("dropped"):
        out.append("")
    return out


def render_markdown(result: dict[str, Any], trace: list[dict[str, Any]]) -> str:
    out = [f"# chaos-score report: {result['repo']}", ""]
    out.append(f"Run dir: `{result['run_dir']}`  ")
    out.append(f"Started {result['started']}, finished {result['finished']}.")
    out.append("")
    model = agent_line(result.get("agent"))
    if model:
        out += [model + ".", ""]

    if result["status"] == COULD_NOT_RUN:
        out += ["## Could not run", "", result["reason"] or "", ""]
        if result["logs"]:
            out += ["Last log lines:", "", "```", result["logs"].rstrip(), "```", ""]
        out += _timeline(trace)
        return "\n".join(out)

    out += [f"**{_headline(result)}**", ""]
    if result["wall_clock_hit"]:
        out += ["The wall-clock limit was reached; experiments after it are not tested.", ""]

    out += ["## Categories", "", *_category_table(result["categories"])]
    if result.get("security"):
        security = result["security"]
        out += ["## Security", "", f"**{_security_headline(security)}**", ""]
        out += ["Scored separately: it doesn't change the resilience score.", ""]
        out += _category_table(security["categories"])
    out += _suggestions_markdown(result, Path(result["run_dir"]))

    out += ["## Experiments", ""]
    for experiment in result["experiments"]:
        flaky = " (flaky: the first two runs disagreed, a third decided)" * experiment["flaky"]
        stake = experiment.get("points_at_stake")
        lost = f", {stake:g} points at stake" if stake else ""
        out += [f"### {experiment['experiment']}: {experiment['outcome']}{lost}{flaky}", ""]
        out += ["| Check | Outcome | Measurement | Threshold |", "|---|---|---|---|"]
        for check in experiment["checks"]:
            out.append(
                f"| {check['name']} | {check['outcome']} | {check['measurement']} "
                f"| {check['threshold']} |"
            )
        out.append("")
        for check in experiment["checks"]:
            if check["evidence"]:
                out.append(f"Evidence for *{check['name']}*:")
                out.append("")
                out += [f"- `{line}`" for line in check["evidence"]]
                out.append("")

    out += _timeline(trace)
    return "\n".join(out)


def _category_table(categories: list[dict[str, Any]]) -> list[str]:
    out = ["| Category | Score | Main finding |", "|---|---|---|"]
    for category in categories:
        earned = category["earned"]
        points = "not tested" if earned is None else f"{earned:g}/{category['weight']}"
        finding = "" if earned is None else _finding(category)
        out.append(f"| {category['title']} | {points} | {finding} |")
    return [*out, ""]


def _timeline(trace: list[dict[str, Any]]) -> list[str]:
    if not trace:
        return []
    lines = ["## Timeline", "", "```"]
    for event in trace:
        details = " ".join(f"{k}={v}" for k, v in event.items() if k not in ("t", "event"))
        if len(details) > 200:
            details = details[:200] + " ..."
        lines.append(f"{event['t'][11:19]}  {event['event']:<10} {details}".rstrip())
    lines += ["```", ""]
    return lines
