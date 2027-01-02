"""Route by discovered test identity; never upload raw browser JSON or private attachments."""

import argparse
import json
import os
import re
import runpy
import sys
from pathlib import Path

MANIFEST = Path(__file__).with_name("skills-coverage.json")
FLOW = re.compile(r"^(SKILLS-E2E-\d+|OBS-E2E-0(?:69|70)):")


def required_runs():
    # A discovered spec may need to pass on multiple topologies.
    result = set()
    for cohort, entries in json.loads(MANIFEST.read_text()).items():
        for entry in entries:
            run = (cohort, entry)
            if run in result:
                raise ValueError(f"Duplicate required run: {run}")
            result.add(run)
    return result


def specs(suites):
    for suite in suites:
        yield from suite.get("specs", [])
        yield from specs(suite.get("suites", []))


def identity(spec):
    match = FLOW.match(spec["title"])
    if match:
        return match[1]
    return f"{spec['file']} › {spec['title']}"


def test_pattern(key):
    if ' › ' not in key:
        return r"\b" + re.escape(key) + ":"
    filename, title = key.split(' › ', 1)
    return re.escape(filename) + r" .*" + re.escape(title) + r"(?: |$)"


def pattern(inventory, cohort):
    # Playwright --grep matches the composed file/describe/test/tags string.
    # Leave its existing quarantine/live grepInvert intact, including on ordinary CI.
    runs = required_runs()
    expected = {key for _, key in runs}
    if cohort == 'ordinary':
        return '^(?!.*(?:' + '|'.join(test_pattern(key) for key in sorted(expected)) + '))'
    seen = set()
    patterns = []
    for spec in specs(inventory["suites"]):
        key = identity(spec)
        if key not in expected:
            if FLOW.match(spec["title"]):
                raise ValueError(f"No owner: {key}")
            continue
        if key in seen:
            raise ValueError(f"Duplicate identity: {key}")
        seen.add(key)
        if (cohort, key) in runs:
            patterns.append(test_pattern(key))
    if seen != expected:
        raise ValueError(f"Absent from discovery: {sorted(expected - seen)}")
    if not patterns:
        raise ValueError(f"Empty selection: {cohort}")
    return "(?:" + "|".join(patterns) + ")"


def passed(report, cohort):
    expected = {key for owner, key in required_runs() if owner == cohort}
    if not expected:
        raise ValueError(f"Unknown cohort: {cohort}")
    seen = set()
    for spec in specs(report["suites"]):
        key = identity(spec)
        if key not in expected or key in seen:
            raise ValueError(f"Unexpected or duplicate test in {cohort}")
        seen.add(key)
        tests = spec["tests"]
        if len(tests) != 1:
            raise ValueError(f"Expected one execution: {key}")
        test = tests[0]
        attempts = [(r["retry"], r["status"]) for r in test["results"]]
        if test["expectedStatus"] != "passed" or test["status"] != "expected" or attempts != [(0, "passed")]:
            raise ValueError(f"Did not pass exactly once: {key}")
    if report.get("errors") or seen != expected:
        raise ValueError(f"Incomplete {cohort} report. Missing: {sorted(expected - seen)}")
    return sorted(seen)


ERROR_NAME = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:Error|Exception)\b")
# The first line of a Playwright locator/expect failure names the action and the
# locator from the (public) spec; expected/received values follow on later lines.
PLAYWRIGHT_LINE = re.compile(r"^(?:[A-Za-z]*Error: )?(?:locator\.|page\.|expect\(|Timed out \d+ms waiting for expect)")
# Only fixed driver codes and one bounded reason are public. A probe can
# otherwise include the entire command line, stderr or a private path.
CODE = r"[a-z][a-z0-9]{0,19}(?:_[a-z0-9]{1,20}){1,7}"
ASSERTION_CODE = re.compile(
    rf"(?:(?:AssertionError(?: \[ERR_ASSERTION\])?|Error): )?({CODE}(?::(?:{CODE}|timeout))?)"
)
CREDENTIAL = re.compile(r"(?:^|[:_])(?:sk|pk|fi|gh[pousr]|github_pat|xox[baprs])_|[a-f0-9]{8}|eyj[a-z0-9_]{8,}")
TOKENISH = re.compile(r"[A-Za-z0-9_\-]{24,}|eyJ[A-Za-z0-9_\-.]+|(?:sk|pk|fi)[-_][A-Za-z0-9_\-]{8,}")
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def safe_detail(message):
    lines = ANSI.sub("", str(message)).strip().splitlines()
    first = lines[0] if lines else ""
    code = ASSERTION_CODE.fullmatch(first)
    if code and len(code[1]) <= 200 and not CREDENTIAL.search(code[1]):
        return code[1]
    if not PLAYWRIGHT_LINE.match(first):
        return ""
    return TOKENISH.sub("[redacted]", first)[:200]


OBSERVATION_TYPE = "skills-observation"
# e2e/lib/skill-cohort-request.ts cohortObservationLine(): status, error code and elapsed time only.
# ... and stepObservationLine(): a step name and its elapsed time only.
# ... and listObservationLine(): a trace- or span-list request (span lines say endpoint=spans), its
# method, filter column/operator/group triples (never values), whether it matched, its status or
# failure text, and when it was sent. No run of 8 hex characters anywhere: every UUID has one (its
# first group), as do longer ids and tokens.
_LIST_FILTER = r"[a-z][a-z0-9_.\-]{0,63}/[a-z_]{1,32}/\d{1,4}"
_LIST_LINE = (r"list (?!.*[0-9a-f]{8})(?:endpoint=spans )?method=[A-Z]{1,7} "
              rf"filters=(?:none|many|unreadable|{_LIST_FILTER}(?:\+{_LIST_FILTER}){{0,15}}) "
              r"matched=(?:true|false) outcome=(?:status-\d{3}|failed-[a-z0-9_.\-]{1,64}|pending)")
OBSERVATION = re.compile(
    rf"^(?:cohort status=\d{{3}} code=[a-z0-9_.\-]{{1,64}}|step [a-z0-9_.\-]{{1,64}}|{_LIST_LINE}) elapsed_ms=\d{{1,7}}$")


def observations(report):
    """The allowlisted observation lines a Skills test recorded (runtime annotations), pass or fail."""
    lines = []
    for spec in specs(report.get("suites", [])):
        for test in spec.get("tests", []):
            notes = list(test.get("annotations") or [])
            for result in test.get("results", []):
                notes += result.get("annotations") or []
            for note in notes:
                text = note.get("description") if isinstance(note, dict) else None
                if (note.get("type") == OBSERVATION_TYPE and isinstance(text, str) and OBSERVATION.match(text)
                        and f"{identity(spec)} | {text}" not in lines):
                    lines.append(f"{identity(spec)} | {text}")
    return lines


def failure_summary(report):
    """Allowlisted outcome of every Skills test: identity, status, error type and location.

    Include only safe_detail from the message. Runner locations can refer to
    transformed modules, so also name the source assertion for native failures.
    """
    lines = []
    for spec in specs(report.get("suites", [])):
        for test in spec.get("tests", []):
            status = test.get("status", "unknown")
            results = test.get("results", [])
            last = results[-1] if results else {}
            where, kind = "", ""
            for error in last.get("errors", []) or ([last["error"]] if last.get("error") else []):
                loc = error.get("location") or {}
                if loc.get("file"):
                    where = f"{Path(loc['file']).name}:{loc.get('line', '?')}"
                found = ERROR_NAME.search(ANSI.sub("", str(error.get("message", "")))[:120])
                kind = found[0] if found else "Error"
                detail = safe_detail(error.get("message", ""))
                if detail:
                    kind = f"{kind} [{detail}]"
                    if where.startswith("j5.mjs:") and detail.startswith("load_check_failed:"):
                        where = f"assertNativeCapture (runner {where})"
                break
            lines.append(f"{identity(spec)} | {status} | {last.get('status', 'not run')} | {kind} {where}".rstrip())
    for error in report.get("errors", []):
        loc = error.get("location") or {}
        lines.append(f"(suite) | error | {Path(loc.get('file', '?')).name}:{loc.get('line', '?')}")
    return lines


# These cases run in skills-e2e-journeys.yml, one ephemeral runner per case:
# the GitHub-hosted ubuntu-24.04 runner by default, or Blacksmith when
# SKILLS_JOURNEY_RUNNER is 'blacksmith' and allow_blacksmith is true (never on
# a fork or unresolvable merge group). Exactly these two (environment, runner)
# (environment, runner) identities are accepted, as pairs. Their reporter
# checks the exact Playwright test, expected status and single attempt before
# emitting its allowlisted result.
# A tuple, not a set: membership by equality, so a non-string value from the
# result JSON is rejected rather than raising on hashing.
JOURNEY_IDENTITIES = (
    ("github", "ubuntu-24.04"),
    ("blacksmith", "blacksmith-8vcpu-ubuntu-2404"),
)


ALL_JOURNEYS = ("j3", "j4", "056", "057", "058", "059", "063")


def journey_cases(expected):
    """Each registered journey's required run key and the record statuses it must report."""
    cases = {case: ((f"campaign-registered-{case}", f"SKILLS-E2E-{case}"), {"campaign": "registered"})
             for case in ("056", "057", "058", "059")}
    cases["063"] = (("registered-recovery", "SKILLS-E2E-063"), {"guest": "registered"})
    for name in ("j3", "j4"):
        (run,) = [run for run in expected if run[0] == "private-harnesses"
                  and run[1].startswith(f"harness/skills-r3/{name}-driver")]
        cases[name] = (run, {"configured": "completed"} if name == "j3" else
                       {"cold": "completed", "configured": "completed"})
    return cases


def selected_journeys(journeys):
    selected = json.loads(journeys) if isinstance(journeys, str) else list(journeys)
    if (not isinstance(selected, list) or len(set(selected)) != len(selected)
            or not set(selected) <= set(ALL_JOURNEYS)):
        raise ValueError("Unknown or duplicated registered journey selection")
    return set(selected)


def registered_passes(directory, commit, sdk, pair_sha, sdk_sha, application_sha, expected, run_id, journeys=ALL_JOURNEYS):
    if not re.fullmatch(r"\d+", str(run_id or "")):
        raise ValueError("The Actions run that produced the registered results is required")
    journeys = selected_journeys(journeys)
    if not all(re.fullmatch(r"[a-f0-9]{64}", value) for value in (pair_sha, sdk_sha, application_sha)):
        raise ValueError("Invalid producer digest")
    cases = {case: value for case, value in journey_cases(expected).items() if case in journeys}
    seen = set()
    for path in directory.rglob("*.json"):
        data = json.loads(path.read_text())
        case = data["case"]
        if case not in cases or path.stem != case or path.parent.name != f"skills-journey-{case}":
            raise ValueError("Unexpected registered result")
        key, statuses = cases[case]
        records = data["records"]
        identity = (data.get("environment"), data.get("runner"))
        if (key in seen or data["sha"] != commit or data["passed"] is not True or data["count"] != 1
                or data["pair_sha256"] != pair_sha or identity not in JOURNEY_IDENTITIES
                or data.get("run_id") != run_id
                or not all((r.get("environment"), r.get("runner")) == identity
                           and r.get("run_id") == run_id for r in records)
                or len(records) != len(statuses) or {r["name"]: r["status"] for r in records} != statuses
                or not all(r["product_head"] == commit and r["sdk_commit"] == sdk for r in records)):
            raise ValueError(f"Invalid or incomplete registered result: {key}")
        # J4 drives the browser/backend; its registration hashes the application manifests, not a Python client.
        if case != "j4":
            wheels = [sdk_sha, application_sha] if case == "063" else [sdk_sha]
            if any(sorted(r["package_hashes"]) != sorted(wheels) for r in records):
                raise ValueError(f"Wrong wheel digests for {case}")
        seen.add(key)
    if seen != {key for key, _ in cases.values()}:
        raise ValueError(f"Missing registered passes: {sorted({key for key, _ in cases.values()} - seen)}")
    return seen


def reconcile(directory, commit, registered=None, sdk=None, pair_sha=None, sdk_sha=None, application_sha=None, run_id=None,
              journeys=ALL_JOURNEYS):
    expected = required_runs()
    seen = set()
    if registered is not None:
        # Journeys this change did not select are not required on this run; dev
        # pushes and nightly runs select all seven.
        chosen = selected_journeys(journeys)
        seen = registered_passes(registered, commit, sdk, pair_sha, sdk_sha, application_sha, expected, run_id, chosen)
        expected = expected - {key for case, (key, _) in journey_cases(expected).items() if case not in chosen}
    cohorts = {cohort for cohort, _ in expected}
    received = set()
    for path in directory.rglob("*.json"):
        receipt = json.loads(path.read_text())
        if path.stem not in cohorts or path.stem in received:
            raise ValueError("Unknown or duplicate execution receipt")
        received.add(path.stem)
        if receipt["commit"] != commit or path.stem != receipt["cohort"]:
            raise ValueError("Wrong checkout or cohort in execution receipt")
        if pair_sha is not None and path.stem != 'campaign-executor':
            if receipt.get('pair_sha256') != pair_sha:
                raise ValueError(f"Wrong package pair: {path.stem}")
            if path.stem != 'typescript' and receipt.get('sdk_sha256') != sdk_sha:
                raise ValueError(f"Wrong SDK wheel: {path.stem}")
            if path.stem == 'application' and receipt.get('application_sha256') != application_sha:
                raise ValueError("Wrong application wheel")
        for key in receipt["passed"]:
            run = (path.stem, key)
            if run in seen or run not in expected:
                raise ValueError(f"Duplicated or misrouted result: {run}")
            seen.add(run)
    if seen != expected:
        raise ValueError(f"Required passes missing: {sorted(expected - seen)}")
    print(f"{len(seen)} required Skills executions passed on {commit}")


def reconcile_verified(directory, registered, pair, commit, sdk, traceai, pair_sha, sdk_sha, application_sha, run_id=None,
                       journeys=ALL_JOURNEYS):
    verifier = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'stack/verify-skill-packages.py'))
    artifacts = verifier['verify'](pair, pair_sha, {'product': commit, 'sdk': sdk, 'traceai': traceai})
    verifier['verify_sums'](pair, artifacts)
    wheel = artifacts['sdk_python']['sha256']
    if wheel != sdk_sha:
        raise ValueError('Verified SDK wheel differs from the independent producer digest')
    reconcile(directory, commit, registered, sdk, pair_sha, wheel, application_sha, run_id, journeys)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ordinary")
    for cmd in ["summary", "observations"]:
        p = sub.add_parser(cmd)
        p.add_argument("report", type=Path)
    for cmd in ["pattern", "receipt"]:
        p = sub.add_parser(cmd)
        p.add_argument("report", type=Path)
        p.add_argument("cohort")
        if cmd == "receipt":
            p.add_argument("commit")
            p.add_argument("out", type=Path)
    p = sub.add_parser("reconcile")
    p.add_argument("directory", type=Path)
    p.add_argument("commit")
    p.add_argument("--registered", type=Path, required=True)
    p.add_argument("--sdk", required=True)
    p.add_argument("--traceai", required=True)
    p.add_argument("--pair", type=Path, required=True)
    p.add_argument("--pair-sha", required=True)
    p.add_argument("--sdk-sha", required=True)
    p.add_argument("--application-sha", required=True)
    p.add_argument("--run-id", required=True, help="Actions run whose registered journeys (hosted or Blacksmith) produced the results")
    p.add_argument("--journeys", required=True, help="JSON list of the registered journeys this run selected")
    args = parser.parse_args()
    try:
        if args.cmd == "summary":
            print("\n".join(failure_summary(json.loads(args.report.read_text()))))
        elif args.cmd == "observations":
            print("\n".join(observations(json.loads(args.report.read_text()))))
        elif args.cmd == "ordinary":
            print(pattern(None, "ordinary"))
        elif args.cmd == "pattern":
            print(pattern(json.loads(args.report.read_text()), args.cohort))
        elif args.cmd == "receipt":
            keys = passed(json.loads(args.report.read_text()), args.cohort)
            receipt = dict(commit=args.commit, cohort=args.cohort, passed=keys)
            if args.cohort != 'campaign-executor':
                receipt['pair_sha256'] = os.environ['SKILL_TRACE_PAIR_SHA256']
                if args.cohort != 'typescript':
                    pair = json.loads((Path(os.environ['RUNNER_TEMP']) / 'skill-pair/pair.json').read_text())
                    receipt['sdk_sha256'] = pair['artifacts']['sdk_python']['sha256']
                if args.cohort == 'application':
                    receipt['application_sha256'] = os.environ['J6_APP_SHA256']
            args.out.write_text(json.dumps(receipt) + "\n")
        else:
            reconcile_verified(args.directory, args.registered, args.pair, args.commit, args.sdk, args.traceai,
                               args.pair_sha, args.sdk_sha, args.application_sha, args.run_id, args.journeys)
    except (OSError, ValueError, KeyError) as exc:
        sys.exit(str(exc))
