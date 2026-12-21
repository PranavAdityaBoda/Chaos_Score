"""A website in a headless browser: does the page survive its API failing?

Chromium (Playwright) loads each page in the plan, first as is, then with every request to the
plan's `api` answered with a 500, never answered, answered with broken JSON, or dropped as if
offline. It records uncaught errors, how long the page takes to show text, how much text it
shows, and whether it comes back once the API does, first on its own and then after a reload.
The served JavaScript is checked for secrets and source maps, and the pages' responses for
security headers. Scored in the separate frontend score.
"""

import json
from typing import Any

from chaos_score.experiments import Context
from chaos_score.plan import Experiment
from chaos_score.sandbox import (
    APP_PROXY_PORT,
    BROWSER,
    TOOLS_PROFILE,
    TOXIPROXY,
    ComposeError,
)
from chaos_score.scoring import PAGE_VISIBLE, Check, Outcome, describe, grade

ERRORS = "no uncaught errors when the API fails"
BLANK = "pages keep their content when the API fails"
RECOVERS = "pages come back when the API does"
SPEED = "pages show content quickly"
HANG = "pages show content while the API hangs"
SECRETS = "no secrets in the served JavaScript"
MAPS = "no source maps served"
HEADERS = "security headers are set"
CHECKS = {  # error handling first: a site the faults leave broken counts there (engine.after_check)
    ERRORS: "ui_errors",
    BLANK: "ui_errors",
    RECOVERS: "ui_recovery",
    SPEED: "ui_speed",
    HANG: "ui_speed",
    SECRETS: "ui_security",
    MAPS: "ui_security",
    HEADERS: "ui_security",
}
BLANK_SHARE = 0.2  # a page showing less than this share of its normal text counts as blank
RECOVER_SECONDS = 30  # after the API comes back
VISIT_SECONDS = 60  # the most one visit can take, for the browser run's time limit
BUILD_MINUTES = 15  # the first run builds the browser image

SCRIPT = """\
# The chaos-score browser. Reads config.json, writes results.json, both in /browser.
import json, re, time
from playwright.sync_api import Error, sync_playwright

cfg = json.load(open("/browser/config.json"))
BASE, API = cfg["base"], cfg["api"]
SECRET_PATTERNS = {
    "AWS access key": r"AKIA[0-9A-Z]{16}",
    "OpenAI or Anthropic key": r"sk-(?:ant-)?[A-Za-z0-9_-]{20,}",
    "Stripe live key": r"[sr]k_live_[0-9A-Za-z]{16,}",
    "GitHub token": r"gh[pousr]_[A-Za-z0-9]{36}",
    "Google API key": r"AIza[0-9A-Za-z_-]{35}",
    "Slack token": r"xox[baprs]-[0-9A-Za-z-]{10,}",
    "private key": r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
}
FAULTS = {
    "error": lambda r: r.fulfill(status=500, content_type="application/json",
                                 body='{"error": "chaos"}'),
    "malformed": lambda r: r.fulfill(status=200, content_type="application/json",
                                     body='{"truncated": '),
    "offline": lambda r: r.abort("internetdisconnected"),
    "hang": lambda r: None,  # never answered
}


def is_api(url):
    return API in url


def text(page):
    try:
        return page.inner_text("body", timeout=1000).strip()
    except Error:
        return ""


def words(value):
    return set(re.findall(r"\\w+", value.lower()))


def back(page, normal):  # 80% of the page's normal words are showing again
    shown = words(text(page))
    return bool(normal) and len(normal & shown) >= 0.8 * len(normal)


def visit(browser, path, mode, normal, scripts):
    context = browser.new_context()
    page = context.new_page()
    errors, result = [], {"page": path, "mode": mode}
    page.on("pageerror", lambda e: errors.append(str(e).splitlines()[0][:200]))
    if scripts is not None:
        page.on("response", lambda r: r.request.resource_type == "script" and scripts.add(r.url))
    if mode in FAULTS:
        context.route(is_api, FAULTS[mode])
    start = time.monotonic()
    try:
        response = page.goto(BASE + path, wait_until="commit", timeout=20000)
        result["status"] = response.status if response else None
        while time.monotonic() - start < 20 and not text(page):
            page.wait_for_timeout(100)
        shown = text(page)
        result["visible"] = round(time.monotonic() - start, 2) if shown else None
        page.wait_for_timeout(2000)  # the page's API calls land and render
        result["text"] = text(page)
        if mode in FAULTS:
            context.unroute(is_api)
            lifted, healed = time.monotonic(), None
            while time.monotonic() - lifted < cfg["recover_seconds"]:
                if back(page, normal):
                    healed = round(time.monotonic() - lifted, 2)
                    break
                page.wait_for_timeout(250)
            result["recovered"] = healed  # seconds after the API came back
            if healed is None:
                page.reload(wait_until="load", timeout=20000)
                page.wait_for_timeout(2000)
                result["after_reload"] = back(page, normal)
    except Error as exc:
        result["failed"] = str(exc).splitlines()[0][:200]
    result["errors"] = errors[:5]
    context.close()
    return result


with sync_playwright() as p:
    browser = p.chromium.launch(args=["--disable-dev-shm-usage"])
    scripts, visits = set(), []
    for path in cfg["pages"]:
        visits.append(visit(browser, path, "baseline", set(), scripts))
    normal = {v["page"]: words(v.get("text", "")) for v in visits}
    for mode in cfg["modes"] if API else []:
        for path in cfg["pages"]:
            visits.append(visit(browser, path, mode, normal[path], None))
    found = []
    request = browser.new_context().request
    for url in sorted(u for u in scripts if u.startswith(BASE)):
        try:
            body = request.get(url).text()
            source_map = request.get(url.split("?")[0] + ".map")
        except Error:
            continue
        found.append({
            "url": url[len(BASE):],
            "secrets": [name for name, rx in SECRET_PATTERNS.items() if re.search(rx, body)],
            "map": source_map.ok and source_map.text().lstrip().startswith("{"),
        })
    browser.close()
json.dump({"visits": visits, "scripts": found}, open("/browser/results.json", "w"))
"""


def browse(ctx: Context, params: Any) -> dict[str, Any] | str:
    """Run the browser; its results, or why there are none."""
    folder = ctx.stack.cwd / BROWSER
    folder.mkdir(exist_ok=True)
    (folder / "browse.py").write_text(SCRIPT)
    (folder / "results.json").unlink(missing_ok=True)
    config = {
        "base": f"http://{TOXIPROXY}:{APP_PROXY_PORT}",
        "pages": params.pages,
        "api": params.api,
        "modes": params.modes,
        "recover_seconds": RECOVER_SECONDS,
    }
    (folder / "config.json").write_text(json.dumps(config))
    visits = len(params.pages) * (1 + (len(params.modes) if params.api else 0))
    ctx.trace("inject", action="browser", pages=params.pages, api=params.api, modes=params.modes)
    try:
        ctx.stack.compose("--profile", TOOLS_PROFILE, "build", BROWSER, timeout=BUILD_MINUTES * 60)
        done = ctx.stack.compose(
            *("--profile", TOOLS_PROFILE, "run", "--rm", BROWSER, "python", "browse.py"),
            check=False,
            timeout=60 + visits * VISIT_SECONDS,
        )
    except ComposeError as exc:
        return str(exc)
    if not (folder / "results.json").is_file():
        return "the browser wrote no results: " + " ".join(done.stderr.strip().splitlines()[-3:])
    return json.loads((folder / "results.json").read_text())


def _new_errors(visit: dict[str, Any], normal: dict[str, Any]) -> list[str]:
    known = set(normal.get("errors", []))
    return [e for e in visit.get("errors", []) if e not in known]


def fault_checks(label: str, visits: list[dict[str, Any]], api: str | None) -> list[Check]:
    if not api:
        reason = "the plan names no `api` for the pages to lose"
        return [
            Check(label, name, CHECKS[name], Outcome.NOT_TESTED, reason)
            for name in (ERRORS, BLANK, RECOVERS)
        ]
    normal = {v["page"]: v for v in visits if v["mode"] == "baseline"}
    faulted = [v for v in visits if v["mode"] != "baseline"]

    def where(v: dict[str, Any]) -> str:
        return f"{v['page']} with the API {v['mode']}"

    errors = [f"{where(v)}: {e}" for v in faulted for e in _new_errors(v, normal[v["page"]])]
    blank = []
    for v in faulted:
        before = len(normal[v["page"]].get("text", ""))
        after = len(v.get("text", ""))
        if after < max(1, BLANK_SHARE * before):
            blank.append(f"{where(v)}: {after} characters of text, {before} normally")
    healed = [v for v in faulted if v.get("recovered") is not None]
    reloaded = [v for v in faulted if v.get("recovered") is None and v.get("after_reload")]
    stuck = [where(v) for v in faulted if v not in healed and v not in reloaded]

    if stuck:
        recovery = Outcome.FAIL, f"{len(stuck)} of {len(faulted)} stayed broken even after a reload"
    elif reloaded:
        recovery = Outcome.PARTIAL, f"{len(reloaded)} of {len(faulted)} needed a reload"
    else:
        recovery = Outcome.PASS, f"all {len(faulted)} came back on their own"
    return [
        Check(label, ERRORS, CHECKS[ERRORS], Outcome.FAIL if errors else Outcome.PASS,
              f"{len(errors)} uncaught errors in {len(faulted)} page loads",
              "no uncaught error that the page doesn't have normally", errors[:5]),
        Check(label, BLANK, CHECKS[BLANK], Outcome.FAIL if blank else Outcome.PASS,
              f"{len(blank)} of {len(faulted)} page loads went blank",
              f"at least {BLANK_SHARE:.0%} of the normal text stays", blank[:5]),
        Check(label, RECOVERS, CHECKS[RECOVERS], *recovery,
              f"back within {RECOVER_SECONDS} s of the API; partial if only a reload does it",
              [f"{w}: still broken after a reload" for w in stuck][:5]),
    ]  # fmt: skip


def speed_check(label: str, name: str, visits: list[dict[str, Any]]) -> Check:
    if not visits:
        return Check(label, name, CHECKS[name], Outcome.NOT_TESTED, "no `hang` mode in the plan")
    times = [v.get("visible") for v in visits]
    worst = None if None in times else max(times)
    lines = [f"{v['page']}: text after {v['visible']} s" for v in visits if v.get("visible")]
    lines += [f"{v['page']}: no text" for v in visits if v.get("visible") is None]
    measurement = "a page never showed text" if worst is None else f"slowest page: {worst} s"
    return Check(label, name, CHECKS[name], grade(worst, PAGE_VISIBLE), measurement,
                 describe(PAGE_VISIBLE), lines[:5])  # fmt: skip


def script_checks(label: str, scripts: list[dict[str, Any]]) -> list[Check]:
    leaks = [f"{s['url']}: {', '.join(s['secrets'])}" for s in scripts if s["secrets"]]
    maps = [f"{s['url']}.map" for s in scripts if s["map"]]
    return [
        Check(label, SECRETS, CHECKS[SECRETS], Outcome.FAIL if leaks else Outcome.PASS,
              f"{len(leaks)} of {len(scripts)} scripts carry a key or token",
              "no API key, token or private key in any script the site serves", leaks[:5]),
        Check(label, MAPS, CHECKS[MAPS], Outcome.PARTIAL if maps else Outcome.PASS,
              f"{len(maps)} of {len(scripts)} scripts have a public source map",
              "no .map file next to the served scripts (partial if there is)", maps[:5]),
    ]  # fmt: skip


def headers_check(ctx: Context, label: str, pages: list[str]) -> Check:
    wanted = {
        "Content-Security-Policy": lambda h: "content-security-policy" in h,
        "framing protection": lambda h: (
            "x-frame-options" in h or "frame-ancestors" in h.get("content-security-policy", "")
        ),
        "X-Content-Type-Options": lambda h: h.get("x-content-type-options", "") == "nosniff",
    }
    missing = []
    for path in pages:
        headers = {k.lower(): v for k, v in ctx.prober.request("GET", path).headers.items()}
        missing += [f"{path}: no {name}" for name, has in wanted.items() if not has(headers)]
    total = len(wanted) * len(pages)
    outcome = Outcome.PASS if not missing else Outcome.PARTIAL
    outcome = Outcome.FAIL if len(missing) == total else outcome
    return Check(label, HEADERS, CHECKS[HEADERS], outcome,
                 f"{total - len(missing)} of {total} headers set",
                 "CSP, framing protection and nosniff on every page", missing[:5])  # fmt: skip


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    params, label = experiment.params, experiment.label
    found = browse(ctx, params)
    if isinstance(found, str):
        browser_checks = [n for n in CHECKS if n != HEADERS]
        checks = [Check(label, n, CHECKS[n], Outcome.NOT_TESTED, found) for n in browser_checks]
    else:
        visits = found["visits"]
        ctx.trace("observe", action="browser", visits=len(visits), scripts=len(found["scripts"]))
        hangs = [v for v in visits if v["mode"] == "hang"] if params.api else []
        checks = [
            *fault_checks(label, visits, params.api),
            speed_check(label, SPEED, [v for v in visits if v["mode"] == "baseline"]),
            speed_check(label, HANG, hangs),
            *script_checks(label, found["scripts"]),
        ]
    return [*checks, headers_check(ctx, label, params.pages)]
