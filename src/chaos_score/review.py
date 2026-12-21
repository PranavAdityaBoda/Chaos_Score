"""A static review for a repo that couldn't run: code patterns that point at resilience problems,
each with its file and line. Pattern matching only, so it is reported as a review, never as a
score."""

import os
import re
from pathlib import Path

from chaos_score.workspace import IGNORED

MAX_FINDINGS = 50
MAX_FILE = 1_000_000
WINDOW = 5  # lines searched for an option given further down a multi-line call

# (file suffixes, pattern, option that makes it fine within WINDOW lines, message)
RULES = [
    ((".py",), r"\brequests\.(get|post|put|patch|delete|head|request)\(", r"\btimeout\b",
     "HTTP call with no timeout: a slow server hangs this request"),
    ((".go",), r"\bhttp\.(Get|Post|PostForm|Head)\(", None,
     "uses Go's default HTTP client, which has no timeout"),
    ((".go",), r"\bhttp\.Client\{", r"\bTimeout\b", "http.Client with no Timeout"),
    ((".js", ".ts", ".mjs"), r"\baxios\.create\(", r"\btimeout\b",
     "axios client with no timeout"),
    ((".py",), r"\.run\(.*\bdebug\s*=\s*True", None,
     "debug mode on: errors show stack traces and the debugger"),
    ((".py",), r"^\s*DEBUG\s*=\s*True\b", None,
     "debug mode on: errors show stack traces and the debugger"),
]  # fmt: skip
CODE = tuple({suffix for suffixes, *_ in RULES for suffix in suffixes})
HEALTH_PATHS = ("/health", "/healthz", "/ready", "/readyz", "/livez", "/ping")
HEALTH_ROUTE = re.compile(rf"""["'`]({"|".join(HEALTH_PATHS)})["'`/]""")


def code_files(root: Path) -> list[Path]:
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED)
        files += [Path(dirpath) / f for f in sorted(filenames) if f.endswith(CODE)]
    return [f for f in files if f.is_file() and f.stat().st_size <= MAX_FILE]


def _call(text: str) -> str:
    """The call or literal that starts `text`, up to its closing bracket."""
    depth = 0
    for i, char in enumerate(text):
        if char in "({":
            depth += 1
        elif char in ")}":
            depth -= 1
            if depth == 0:
                return text[: i + 1]
    return text


def static_review(root: Path) -> list[str]:
    """`file:line: message` for each match, plus a note when no health route was found."""
    findings, has_health = [], False
    for file in code_files(root):
        lines = file.read_text(errors="replace").splitlines()
        has_health = has_health or any(HEALTH_ROUTE.search(line) for line in lines)
        for suffixes, pattern, fine, message in RULES:
            if not file.name.endswith(suffixes):
                continue
            for n, line in enumerate(lines, 1):
                match = re.search(pattern, line)
                if not match:
                    continue
                text = "\n".join(lines[n - 1 : n - 1 + WINDOW])[match.start() :]
                if fine and re.search(fine, _call(text)):
                    continue
                findings.append(f"{file.relative_to(root)}:{n}: {message}")
    if not has_health:
        findings.append(f"no health route found (looked for {', '.join(HEALTH_PATHS)})")
    return findings[:MAX_FINDINGS]
