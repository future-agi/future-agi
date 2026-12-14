#!/usr/bin/env python3
"""Fails unless every shard of a Backend CI run collected the same test ids in the same order.

    check_collected_ids.py EXPECTED_SHARDS RECORD [RECORD ...]

    check_collected_ids.py --terminal

In Actions, --terminal also verifies artifact identity, checks the latest
producer of each matrix leg and compares independent per-suite inventories
with completed pytest protocols. The file-only mode checks collection order.
"""

import collections
import concurrent.futures
import datetime
import hashlib
import io
import itertools
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path

SHOWN = 40
_SHARD_DIR = re.compile(r"^collected-ids-([a-z0-9_]+)-([1-9][0-9]*)$")
_HEX64 = re.compile(r"[0-9a-f]{64}")
# The run-time skips that are expected, as rules: a test-file glob AND a reason
# pattern. A skip is allowed only when both match, so a rule cannot swallow a
# new skip with another reason in a covered file, nor the same reason elsewhere.
RUNTIME_SKIP_RULES = Path(__file__).with_name("runtime-skips.json")


def differing(records):
    """The lines that some records hold more often than others, with the number of records that hold each."""
    counts = [collections.Counter(lines) for lines in records]
    odd = (
        (line, sum(1 for count in counts if count[line]))
        for line in set().union(*counts)
        if len({count[line] for count in counts}) > 1
    )
    return sorted(odd, key=lambda found: found[0].partition(" ")[2])


def read(path):
    with open(path, encoding="utf-8", errors="surrogateescape") as handle:
        return [line for line in handle.read().splitlines() if line]


def file_digest(path):
    """A digest of a record, read in pieces."""
    found = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            found.update(block)
    return found.hexdigest()


def _suite_of(path):
    """Suite name from an Actions shard directory ``collected-ids-<suite>-<n>``."""
    match = _SHARD_DIR.fullmatch(Path(path).parent.name)
    return match.group(1) if match else None


def _check_identical_records(paths, label):
    """Verify every record file holds the exact same non-empty lines in order."""
    expected = len(paths)
    if len({file_digest(path) for path in paths}) == 1:
        collected = read(paths[0])
        if collected:
            prefix = f"{label}: " if label else ""
            sys.stdout.write(
                f"{prefix}{expected} shards collected the same {len(collected)} tests in the same order\n"
            )
            return set(collected)
    records = [read(path) for path in paths]
    if not all(records):
        sys.stdout.write(
            "::error title=Collection records::a shard collected no test at all;"
            " a run that collects nothing proves nothing\n"
        )
        return None
    odd = differing(records)
    if not odd and all(record == records[0] for record in records):
        prefix = f"{label}: " if label else ""
        sys.stdout.write(
            f"{prefix}{expected} shards collected the same {len(records[0])} tests in the same order\n"
        )
        return set(records[0])
    for line, count in odd[:SHOWN]:
        sys.stdout.write(f"in {count} of {expected} shards: {line.partition(' ')[2]}\n")
    if odd:
        problem = (
            f"{len(odd)} test ids are not the same in every shard."
            " The usual cause is a random value in a parametrize list, such as uuid4():"
            " use a fixed value or pass ids=."
        )
    else:
        other = next(record for record in records if record != records[0])
        at = next(
            i for i, (a, b) in enumerate(zip(records[0], other, strict=True)) if a != b
        )
        sys.stdout.write(
            f"position {at + 1}: {records[0][at].partition(' ')[2]}\n"
            f"         against: {other[at].partition(' ')[2]}\n"
        )
        problem = "the shards collected the same tests in a different order."
    sys.stdout.write(
        f"::error title=Shards collected different tests::{problem}"
        " pytest-split can then run a test twice or never."
        " After the fix, re-run all jobs: a re-run of the failed jobs reads the same records.\n"
    )
    return None


def _check_shard_plan_records(paths, label):
    """Verify a hybrid file-partitioned suite: identical plan + shared order, disjoint owned."""
    plan_files = [Path(path).with_name("shard-plan.sha256") for path in paths]
    shared_files = [Path(path).with_name("collected-ids-shared.txt") for path in paths]
    if not (
        all(p.is_file() for p in plan_files) and all(p.is_file() for p in shared_files)
    ):
        sys.stdout.write(
            f"::error title=Collection records::{label or 'suite'}: mixed shard-plan and"
            " whole-suite collection records; re-run all jobs\n"
        )
        return None
    digests = []
    for path in plan_files:
        value = path.read_text(encoding="utf-8").strip()
        if not _HEX64.fullmatch(value):
            sys.stdout.write(
                f"::error title=Collection records::{label or 'suite'}: invalid shard-plan digest\n"
            )
            return None
        digests.append(value)
    if len(set(digests)) != 1:
        sys.stdout.write(
            f"::error title=Collection records::{label or 'suite'}: shards disagree on shard-plan digest\n"
        )
        return None
    if len({file_digest(path) for path in shared_files}) != 1:
        shared_records = [read(path) for path in shared_files]
        odd = differing(shared_records)
        for line, count in odd[:SHOWN]:
            sys.stdout.write(
                f"in {count} of {len(paths)} shards (shared): {line.partition(' ')[2]}\n"
            )
        sys.stdout.write(
            "::error title=Shards collected different tests::shared heavy files were not"
            " collected identically in every shard. After the fix, re-run all jobs.\n"
        )
        return None
    shared_lines = read(shared_files[0])
    shared_counts = collections.Counter(shared_lines)
    owned_seen = set()
    for path in paths:
        lines = read(path)
        if not lines:
            sys.stdout.write(
                "::error title=Collection records::a shard collected no test at all;"
                " a run that collects nothing proves nothing\n"
            )
            return None
        counts = collections.Counter(lines)
        if any(counts[line] < need for line, need in shared_counts.items()):
            sys.stdout.write(
                f"::error title=Collection records::{label or 'suite'}: shard record omits"
                " shared heavy-file tests\n"
            )
            return None
        owned_counts = counts - shared_counts
        for line, qty in owned_counts.items():
            if qty != 1 or line in owned_seen:
                sys.stdout.write(
                    f"::error title=Shards collected different tests::{label or 'suite'}:"
                    f" duplicate owned test across shards: {line.partition(' ')[2]}\n"
                )
                return None
            owned_seen.add(line)
    union = set(shared_lines) | owned_seen
    prefix = f"{label}: " if label else ""
    sys.stdout.write(
        f"{prefix}{len(paths)} shards verified shard plan {digests[0][:12]}"
        f" ({len(shared_lines)} shared + {len(owned_seen)} owned = {len(union)} tests)\n"
    )
    return union


def main(argv):
    if len(argv) < 3 or not argv[1].isdigit():
        sys.stderr.write(__doc__ or "")
        return 2
    expected, paths = int(argv[1]), argv[2:]
    if len(paths) != expected or expected < 2:
        sys.stdout.write(
            f"::error title=Collection records::found {len(paths)} records for {expected} shards"
            " (a check of fewer than two proves nothing)\n"
        )
        return 1
    suites = [_suite_of(path) for path in paths]
    if all(suite is not None for suite in suites):
        by_suite = collections.defaultdict(list)
        for suite, path in zip(suites, paths, strict=True):
            by_suite[suite].append(path)
    else:
        by_suite = {None: list(paths)}
    collected_by_suite = {}
    for suite, suite_paths_list in sorted(
        by_suite.items(), key=lambda pair: "" if pair[0] is None else pair[0]
    ):
        has_plan = any(
            Path(p).with_name("shard-plan.sha256").is_file()
            or Path(p).with_name("collected-ids-shared.txt").is_file()
            for p in suite_paths_list
        )
        if has_plan:
            union = _check_shard_plan_records(suite_paths_list, suite)
        elif len(suite_paths_list) == 1:
            lines = read(suite_paths_list[0])
            if not lines:
                sys.stdout.write(
                    "::error title=Collection records::a shard collected no test at all;"
                    " a run that collects nothing proves nothing\n"
                )
                return 1
            sys.stdout.write(f"{suite}: 1 shard collected {len(lines)} tests\n")
            union = set(lines)
        else:
            union = _check_identical_records(suite_paths_list, suite)
        if union is None:
            return 1
        collected_by_suite[suite] = union
    if len(collected_by_suite) > 1:
        seen_digests = {}
        overlaps = []
        for suite, lines in collected_by_suite.items():
            for line in lines:
                digest = line.partition(" ")[0]
                other = seen_digests.get(digest)
                if other is not None and other != suite:
                    overlaps.append((other, suite, line.partition(" ")[2]))
                else:
                    seen_digests[digest] = suite
        if overlaps:
            for left, right, test in sorted(overlaps)[:SHOWN]:
                sys.stdout.write(f"in both {left} and {right}: {test}\n")
            sys.stdout.write(
                f"::error title=Suites collected overlapping tests::{len(overlaps)} test ids"
                " were collected by more than one suite.\n"
            )
            return 1
    return 0


def runtime_skips(rows):
    """Read observed skips independently of whether the whole inventory qualifies."""
    evidence = []
    for key, label, phases in rows:
        skipped = [
            {"phase": phase, "reason": details[0] if details else "not recorded"}
            for phase, status, *details in phases
            if status == "runtime-skip" and len(details) <= 1
        ]
        if skipped:
            evidence.append({"id": key, "test": label, "skips": skipped})
    return evidence


def check_terminals(expected, rows):
    """Compare an independent marker-filtered inventory to completed protocols."""

    def protocols(status):
        return (
            [["setup", status], ["teardown", "passed"]],
            [["setup", "passed"], ["call", status], ["teardown", "passed"]],
        )

    allowed = {
        "pass": ([["setup", "passed"], ["call", "passed"], ["teardown", "passed"]],),
        "skip": protocols("declared-skip"),
        "xfail": protocols("xfail"),
        "xfail-or-xpass": protocols("xfail") + protocols("xpass"),
    }
    eligible = {key: expectation for key, _, expectation in expected}
    if not eligible or len(eligible) != len(expected):
        raise ValueError("empty or duplicated eligible inventory")
    seen = set()
    for key, label, phases in rows:
        protocol = []
        subtest_skipped = False
        for entry in phases:
            phase, status, *details = entry
            if status == "runtime-skip" and len(details) <= 1:
                if phase == "subtest" and protocol == [["setup", "passed"]]:
                    subtest_skipped = True
                    continue
                if phase == "teardown":
                    # A skipped finalizer still needs a valid setup/call sequence.
                    status = "passed"
            elif details:
                raise ValueError(f"malformed terminal phase: {label!r} {entry!r}")
            protocol.append([phase, status])
        if (
            key in seen
            or key not in eligible
            or (subtest_skipped and not any(phase == "call" for phase, _ in protocol))
            or (
                protocol not in allowed[eligible[key]]
                and protocol not in protocols("runtime-skip")
            )
        ):
            raise ValueError(
                f"unexpected, repeated or incomplete terminal: {label!r} {phases!r}"
            )
        seen.add(key)
    if seen != eligible.keys():
        missing = [label for key, label, _ in expected if key not in seen]
        raise ValueError(f"{len(missing)} tests never finished; first: {missing[0]!r}")


def apply_retries(rows, retries):
    """The shard re-ran its failed tests once (backend-ci.yml, Run shard).

    Each retry row replaces the failed row of the same test, and
    check_terminals then judges the retry. Only a test whose first row has a
    failed phase may have a retry row, and only one. A retry that skips at
    run time did not pass: the step exits 0 for it, so it is refused here.
    """
    failed = {
        key
        for key, _, phases in rows
        if any(status == "failed" for _, status, *_ in phases)
    }
    retried = {}
    for row in retries:
        key, label, phases = row
        if key not in failed or key in retried:
            raise ValueError(f"unexpected or repeated retry: {label!r}")
        if any(status == "runtime-skip" for _, status, *_ in phases):
            raise ValueError(f"a failed test skipped on its retry: {label!r}")
        retried[key] = row
    return [retried.get(row[0], row) for row in rows]


RUNS = ("oss", "internal")
# The same limit as the e2e list (e2e/scripts/shard-report.mjs MAX_RUNTIME_SKIP_DAYS).
MAX_RUNTIME_SKIP_DAYS = 45
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
GLOB = re.compile(r"[*?\[\]]")


def annotation(text):
    """Workflow-command data: % and line breaks escaped, as Actions requires."""
    return str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def read_runtime_skip_rules(path=RUNTIME_SKIP_RULES, today=None):
    """The committed rules. Fails closed: a broken rule stops the check.

    Every rule names the exact test files it covers, each with the number of
    tests measured to skip there (its cap), optionally the exact node ids it
    is limited to, an anchored reason, why, the
    ticket that removes it, an owner and an expiry at most 45 days after
    `today` (the run date). An expired rule is still read but allows nothing.
    A rule may name the kind of run it covers: "oss" (a fork pull request or a
    merge group, without the private package) or "internal". Without it a rule
    covers both. A rule whose skips depend on data other tests leave behind
    says why in "varies": each of its files then maps to the number of tests the
    inventory collects there, an upper bound, and matching nothing is no problem.
    """
    today = today or datetime.datetime.now(datetime.UTC).date()
    entries = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise ValueError(f"{path}: expected a list")
    rules = []
    for entry in entries:
        fields = ("reason", "why", "issue", "owner", "expires")
        if not isinstance(entry, dict) or any(
            not isinstance(entry.get(field), str) or not entry[field].strip()
            for field in fields
        ):
            raise ValueError(
                f"{path}: each rule needs reason, why, issue, owner and expires: {entry!r}"
            )
        files = entry.get("files")
        if (
            not isinstance(files, dict)
            or not files
            or any(
                not isinstance(name, str)
                or not name.endswith(".py")
                or name.startswith("/")
                or GLOB.search(name)
                or type(count) is not int
                or count < 1
                for name, count in files.items()
            )
        ):
            raise ValueError(
                f"{path}: files maps each exact test file to its measured count: {entry!r}"
            )
        tests = entry.get("tests")
        if tests is not None and (
            not isinstance(tests, list)
            or not tests
            or any(
                not isinstance(test, str)
                or test.split("::", 1)[0] not in files
                or "::" not in test
                or re.search(r"[*?]", test)
                for test in tests
            )
        ):
            raise ValueError(
                f"{path}: tests lists exact node ids inside the rule's files: {entry!r}"
            )
        if not entry["reason"].startswith("^"):
            raise ValueError(f"{path}: a reason is anchored at its start: {entry!r}")
        if not DATE.fullmatch(entry["expires"]):
            raise ValueError(f"{path}: expires is a YYYY-MM-DD date: {entry!r}")
        expires = datetime.date.fromisoformat(entry["expires"])
        if (expires - today).days > MAX_RUNTIME_SKIP_DAYS:
            raise ValueError(
                f"{path}: a rule expires at most {MAX_RUNTIME_SKIP_DAYS} days ahead: {entry!r}"
            )
        if entry.get("runs", "oss") not in RUNS:
            raise ValueError(f"{path}: runs is one of {RUNS}: {entry!r}")
        if "varies" in entry and (
            not isinstance(entry["varies"], str) or not entry["varies"].strip()
        ):
            raise ValueError(
                f"{path}: varies says why a rule's count depends on other tests: {entry!r}"
            )
        rules.append(
            {
                **entry,
                "pattern": re.compile(entry["reason"]),
                "expired": expires < today,
            }
        )
    return rules


def covers(row, rule):
    """Whether a rule's files, run kind and reason cover every skip of a row.

    The test path is the one the independent inventory recorded for this id
    (bind_to_inventory), not the label of the terminal row: a row the
    inventory does not know is never covered.
    """
    test = row.get("inventory_test")
    return bool(test) and (
        rule.get("runs", row.get("runs")) == row.get("runs")
        and test.split("::", 1)[0] in rule["files"]
        and ("tests" not in rule or test in rule["tests"])
        and all(rule["pattern"].search(skip["reason"]) for skip in row["skips"])
    )


def allowing_rule(row, rules):
    """The index of the unexpired rule that covers every skip of a row, or None."""
    for index, rule in enumerate(rules):
        if not rule["expired"] and covers(row, rule):
            return index
    return None


def bind_to_inventory(skips, expected):
    """Give each skip row the test path the independent inventory has for its id."""
    labels = {
        key: label for inventory in expected.values() for key, label, _ in inventory
    }
    for row in skips:
        if row["id"] in labels:
            row["inventory_test"] = labels[row["id"]]
    return skips


def report_runtime_skips(
    skips,
    *,
    partial,
    enforce,
    report_path,
    summary_path,
    rules=None,
    runs=RUNS,
    inventory_files=None,
    collected=None,
    today=None,
):
    """Publish the full list in either mode before optionally failing qualification.

    Skips a rule of runtime-skips.json covers, up to the rule's count in each
    file, are listed under "allowed" with the rule; the others are unexpected.
    Rule problems are errors, judged on the whole run: an expired rule that
    still matches, and on complete evidence only, a file over its count, a
    scheduled rule file that matched nothing (unless the rule varies), and a
    varying rule whose bound is not what the inventory collected for the file
    (`collected`). Unexpected skips and rule problems fail an enforced,
    complete run.
    """
    rules = read_runtime_skip_rules(today=today) if rules is None else rules
    skips.sort(key=lambda row: (row["suite"], row["group"], row["test"], row["id"]))
    recorded = collections.Counter((row["suite"], row["group"]) for row in skips)
    allowed = []
    unexpected = []
    used = collections.Counter()
    over = collections.Counter()
    for row in skips:
        index = allowing_rule(row, rules)
        if index is not None:
            path = row["inventory_test"].split("::", 1)[0]
            if used[index, path] < rules[index]["files"][path]:
                used[index, path] += 1
                allowed.append(
                    {**row, "rule": rules[index]["why"], "issue": rules[index]["issue"]}
                )
                continue
            over[index, path] += 1
        unexpected.append(row)
    # Counts are judged on the whole run, and only on complete evidence.
    problems = (
        []
        if partial
        else [
            f"{path}: {used[key] + count} tests skip under the rule for {rules[key[0]]['issue']},"
            f" above its {'bound' if 'varies' in rules[key[0]] else 'measured'}"
            f" {rules[key[0]]['files'][path]}"
            for key, count in sorted(over.items())
            for path in [key[1]]
        ]
    )
    for index, rule in enumerate(rules):
        if rule["expired"]:
            matching = sum(covers(row, rule) for row in unexpected)
            if matching:
                problems.append(
                    f"the rule for {rule['issue']} expired on {rule['expires']};"
                    f" its {matching} tests count as unexpected ({rule['owner']})"
                )
        elif not partial and rule.get("runs", runs[0]) in runs:
            # Only a file this run's inventory scheduled can be stale: per-change
            # selection does not run every suite, and an internal run says
            # nothing about a fork-only rule.
            for path, count in rule["files"].items():
                if "varies" in rule:
                    if collected is not None and collected.get(path, count) != count:
                        problems.append(
                            f"{path}: the rule for {rule['issue']} bounds it at {count} tests,"
                            f" but the inventory collected {collected[path]}"
                        )
                    continue
                if (inventory_files is None or path in inventory_files) and not used[
                    index, path
                ]:
                    problems.append(
                        f"{path}: the rule for {rule['issue']}"
                        + (f" ({rule['runs']} runs)" if "runs" in rule else "")
                        + " matched nothing;"
                        " remove it from futureagi/.ci/runtime-skips.json"
                    )
    Path(report_path).write_text(
        json.dumps(
            {
                "partial": partial,
                "enforced": enforce,
                "tests": unexpected,
                "allowed": allowed,
                "rule_problems": problems,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    allowed_counts = collections.Counter(
        (row["suite"], row["group"]) for row in allowed
    )
    title = "Unexpected backend runtime skip" + (
        " (partial evidence)" if partial else ""
    )
    for row in unexpected:
        reasons = "; ".join(
            f"{skip['phase']}: {skip['reason']}" for skip in row["skips"]
        )
        text = f"{row['suite']}/{row['group']} {row['test']}: {reasons}"
        sys.stdout.write(f"::warning title={title}::{annotation(text)}\n")
    for problem in problems:
        sys.stdout.write(
            f"::error title=Backend run-time skip rule::{annotation(problem)}\n"
        )
    with open(summary_path, "a", encoding="utf-8") as summary:
        summary.write(
            f"## Backend runtime skips: {len(skips)} "
            f"({len(allowed)} allowed, {len(unexpected)} unexpected)\n\n"
        )
        if partial:
            summary.write(
                "Partial evidence only: backend qualification failed. Counts are not run totals.\n\n"
            )
        summary.write(
            "Mode: "
            + ("enforced" if enforce else "report-only")
            + ". See `backend-runtime-skips` for tests and reasons.\n\n"
        )
        summary.write(
            "| Suite | Shard | Recorded tests with runtime skips | Allowed | Unexpected |\n"
            "|---|---:|---:|---:|---:|\n"
        )
        for (suite, group), count in sorted(recorded.items()):
            allowed_here = allowed_counts[suite, group]
            summary.write(
                f"| {suite} | {group} | {count} | {allowed_here} | {count - allowed_here} |\n"
            )
        if not recorded and not partial:
            summary.write("| All | All | 0 | 0 | 0 |\n")
        summary.write(f"\nAllowed by runtime-skips.json: {len(allowed)} tests.\n\n")
        per_rule = collections.Counter()
        for (index, _), count in used.items():
            per_rule[index] += count
        for index, count in sorted(per_rule.items()):
            rule = rules[index]
            total = sum(rule["files"].values())
            summary.write(
                f"- {count} (of {f'up to {total} collected' if 'varies' in rule else f'{total} measured'}), {rule['issue']},"
                f" {rule['owner']}, expires {rule['expires']}: {rule['why']}\n"
            )
        if problems:
            summary.write("\nRule problems:\n\n")
            for problem in problems:
                summary.write(f"- {problem}\n")
    if enforce and not partial and (unexpected or problems):
        raise ValueError(
            f"{len(unexpected)} eligible tests reported unexpected runtime skips;"
            f" {len(problems)} runtime-skip rule problems"
        )


def producer_attempt(matches, name):
    """The latest job of a leg, and the attempt that produced its receipt.

    "Re-run failed jobs" starts a new attempt in which each job it does not
    re-run appears again as a copy: the new run_attempt, but the original
    start and end times, and no new artifact. So a leg's receipt carries the
    earliest attempt of the copies of its latest job, the same rule as the
    e2e report (e2e/scripts/shard-report.mjs shardAttempts). Fails closed:
    the latest job must have finished, and its copies must be consecutive.
    """
    matches = sorted(matches, key=lambda job: job["run_attempt"], reverse=True)
    if (
        not matches
        or not matches[0].get("started_at")
        or not matches[0].get("completed_at")
    ):
        raise ValueError(f"missing producer job {name!r}")
    attempts = [job["run_attempt"] for job in matches]
    if len(set(attempts)) != len(attempts):
        raise ValueError(f"repeated producer job {name!r}")
    latest = matches[0]
    copies = [
        job
        for job in matches
        if (job.get("started_at"), job.get("completed_at"))
        == (latest["started_at"], latest["completed_at"])
    ]
    first = copies[-1]["run_attempt"]
    if len(copies) != latest["run_attempt"] - first + 1:
        raise ValueError(f"inconsistent producer copies {name!r}")
    return latest, first


# GitHub's clock rounds to the second. The two attempts of a shard are minutes
# apart, so this slack can never admit the other attempt's artifact.
PRODUCED_SLACK = datetime.timedelta(seconds=2)


def _instant(value):
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))


def produced_by(artifacts, job):
    """The artifacts uploaded while this job ran.

    A full re-run lists each shard's artifact once per attempt under the same
    name (run 45532046719 listed collected-ids-metrics-11 twice), and an
    artifact names no attempt. The job that uploaded it does: the artifact was
    created between its start and end. A copy of a job that "Re-run failed
    jobs" did not re-run keeps the original's times, so it matches the
    original's artifact.
    """
    if not job.get("started_at") or not job.get("completed_at"):
        return []
    start = _instant(job["started_at"]) - PRODUCED_SLACK
    end = _instant(job["completed_at"]) + PRODUCED_SLACK
    return [
        artifact
        for artifact in artifacts
        if artifact.get("created_at")
        and start <= _instant(artifact["created_at"]) <= end
    ]


def shard_artifacts(listed, job):
    """The leg's artifacts from its producing job: all of them when only one is
    listed (its receipt still has to name the producing attempt), else those
    the producing job uploaded."""
    return listed if len(listed) <= 1 else produced_by(listed, job)


def malformed_inventory(inventory):
    """Whether an inventory is not a list of [id, test path, expectation] rows."""
    return not isinstance(inventory, list) or any(
        not isinstance(item, list)
        or len(item) != 3
        or not all(isinstance(field, str) for field in item[:2])
        for item in inventory
    )


# A GitHub API read can fail for a moment or come back cut short: gh then says
# "unexpected end of JSON input" (run 45334240608), or the HTTP/2 stream is
# reset ("stream error: stream ID 1; CANCEL; received from peer", run
# 46548396301). Such a read is retried from scratch, then fails closed with
# the exact error. A partial response is never used.
#
# GitHub can also answer 5xx for minutes: on 4 Dec 2026 (00:16-00:26Z) the
# jobs listing gave HTTP 502 for longer than four tries (14 s of pauses), and
# nine merge groups were ejected. So a read is retried for a time budget, not
# a number of tries: pauses of 2, 4, 8, 16, then 30 s each, while the time
# since the read's first try plus the next pause stays within the budget (14
# tries, 300 s of pauses, when every try fails at once). Each try may take at
# most API_ATTEMPT_TIMEOUT_SECONDS: a hung gh is killed and counts as one
# transient failure, so one read takes at most about 300 + 60 s.
API_RETRY_BUDGET_SECONDS = 300
API_BACKOFF_CAP_SECONDS = 30
API_ATTEMPT_TIMEOUT_SECONDS = 60
# The verdict makes many reads (both listings in each settle round, then up to
# 42 downloads in 6 threads), so their budgets must not add up. Once
# --terminal starts, no retry pause may end later than this many seconds on:
# 180 s of settle pauses, a 300 s outage and 60 s of margin. After that a
# transient failure fails at once. retry_deadline holds that instant
# (time.monotonic()); only the --terminal entry point sets it, so a lone read
# (and a unit test) has no process cutoff.
API_RETRY_CUTOFF_SECONDS = 540
retry_deadline = None
TRANSIENT = re.compile(
    r"unexpected end of JSON input|HTTP 5\d\d|HTTP 429|rate limit|timed? ?out"
    r"|connection (?:reset|refused)|\bEOF\b|TLS handshake|temporarily unavailable"
    r"|Bad Gateway|Service Unavailable|Gateway Timeout"
    r"|stream error: stream ID \d+|RST_STREAM"
    r"|context deadline exceeded|INTERNAL_ERROR|error connecting to",
    re.IGNORECASE,
)


def api_backoff(attempt):
    """The pause after the attempt-th failed try: 2, 4, 8, 16, then 30 s each."""
    return min(2**attempt, API_BACKOFF_CAP_SECONDS)


class GhApiError(subprocess.CalledProcessError):
    """A gh api read that failed: names the read, its tries, the time spent and
    gh's own error."""

    def __init__(self, returncode, cmd, stderr, tries, elapsed=0.0):
        super().__init__(returncode, cmd, stderr=stderr)
        self.tries = tries
        self.elapsed = elapsed

    def __str__(self):
        error = (self.stderr or b"").decode("utf-8", "replace").strip()
        return (
            f"{' '.join(self.cmd)} failed after {self.tries} tries"
            f" in {self.elapsed:.0f} s: {error}"
        )


def gh_api(
    args, *, parse_json=True, check=None, run=None, pause=None, clock=None, once=False
):
    """`gh api ARGS`: its parsed JSON, or its bytes when parse_json is false.

    check, if given, takes the result and says what is wrong with it (None when
    it is whole); a wrong result is read again, like one cut short, within the
    same budget. once, if true, makes one try only: any failure (a 403 or 429
    included) raises at once, never retried. run, pause and clock stand in for
    subprocess.run, time.sleep and time.monotonic in tests.
    """
    cmd = ["gh", "api", *args]
    run = run or subprocess.run
    pause = pause or time.sleep
    clock = clock or time.monotonic
    started = clock()
    slept = 0
    for attempt in itertools.count(1):
        problem = None
        try:
            result = run(cmd, capture_output=True, timeout=API_ATTEMPT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            # subprocess.run has killed the hung gh: 124, as timeout(1) exits.
            returncode, transient = 124, True
            stderr = f"no answer within {API_ATTEMPT_TIMEOUT_SECONDS} s".encode()
        else:
            returncode, stderr = result.returncode, result.stderr or b""
            transient = bool(TRANSIENT.search(stderr.decode("utf-8", "replace")))
        if returncode == 0:
            value = result.stdout
            if parse_json:
                try:
                    value = json.loads(value)
                except ValueError as exc:
                    problem = f"cut-short JSON ({exc})"
            if problem is None and check is not None:
                problem = check(value)
            if problem is None:
                return value
            transient = True
        # A pause sleeps at least its length, so the pauses alone bound the
        # time spent, even under a test's clock that pauses do not move.
        elapsed = max(clock() - started, slept)
        delay = api_backoff(attempt)
        if (
            not transient
            or once
            or elapsed + delay > API_RETRY_BUDGET_SECONDS
            or (retry_deadline is not None and clock() + delay > retry_deadline)
        ):
            if problem is not None:
                raise ValueError(
                    f"{' '.join(cmd)}: {problem}, after {attempt} tries"
                    f" in {elapsed:.0f} s"
                )
            raise GhApiError(returncode, cmd, stderr, attempt, elapsed)
        reason = problem or stderr.decode("utf-8", "replace").strip()
        warning = f"{' '.join(cmd)}: {reason[-500:]}; try {attempt + 1} in {delay} s"
        sys.stdout.write(
            f"::warning title=GitHub API read retried::{annotation(warning)}\n"
        )
        pause(delay)
        slept += delay
    raise AssertionError("unreachable")


def run_date(root):
    """The run's creation date (UTC), which every attempt of the run shares."""
    created = gh_api([root])["created_at"]
    return datetime.date.fromisoformat(created[:10])


def pages(endpoint, field):
    # Every page again on each try: a cut-short listing is never completed.
    return [
        row
        for page in gh_api(["--paginate", "--slurp", endpoint])
        for row in page[field]
    ]


# GitHub can list a run's jobs seconds behind the jobs themselves: merge group
# run 45343675711 read its jobs between 07:30:08 and 07:30:17Z without metrics
# shard 4, which had finished at 07:30:04Z (its artifact was already listed).
# The verdict knows every planned producer, so it reads both listings again,
# in full, until each producer is listed as finished in this run attempt with
# its artifact listed (the artifacts listing is held to the same rule), pausing
# this many seconds between reads (180 in all). Then it judges what is listed:
# nothing missing is ever taken as present.
SETTLE_PAUSES = (5, 10, 15, 30, 30, 45, 45)
# After a hosted rerun of preempted GCE shards, this run's listings are read
# as well, but once: no settle rounds (each round is REST calls a routed group
# spends that a hosted one does not; .github/scripts/gce_route.py
# FOLLOW_ON_CALLS). The rerun jobs had finished before this job started, and
# the GCE run's listings are read first; this wait (no call) before the one
# read covers the seconds the jobs listing can lag. A producer still unlisted
# then fails the verdict, naming it: red, never a pass.
RERUN_SETTLE_PAUSES = ()
RERUN_LISTING_WAIT = 30
# The jobs listing is read 30 to a page. On a large run GitHub answered
# per_page=100 with HTTP 502 three times in a row while per_page=30 returned
# every job in under 3 s, so the smaller page is what makes retries useful.
JOBS_PAGE_SIZE = 30
# That one read of this run's listings after a hosted rerun: one REST call per
# page, never retried, at most this many pages in all (CappedPages; the same
# figure as .github/scripts/gce_route.py RERUN_PARITY_PAGES, pinned equal).
# Any failure, a 403 or 429 included, fails the verdict at once: red, never
# a pass. The jobs listing stays filter=all: producer_attempt finds the
# producing attempt from the copies a later attempt lists, and filter=latest
# would list only the copy, whose attempt is not the receipt's. On attempt 1
# both listings fit in 3 jobs pages and 1 artifacts page; a later attempt lists
# every attempt's jobs and is refused, red, once it needs more pages.
RERUN_PAGE_CAP = 4


class CappedPages:
    """A listing reader that counts its REST calls: one try per page, never a
    retry, and no page past `cap` pages in all. A listing's page count comes
    from its first page's total_count; one that needs more pages than are left
    is refused before they are read."""

    def __init__(self, cap):
        self.cap = cap
        self.calls = 0

    def page(self, endpoint, number):
        if self.calls >= self.cap:
            raise ValueError(f"{endpoint}: the {self.cap}-page read budget is spent")
        self.calls += 1
        return gh_api([f"{endpoint}&page={number}"], once=True)

    def __call__(self, endpoint, field):
        size = int(re.search(r"[?&]per_page=([0-9]+)", endpoint)[1])
        first = self.page(endpoint, 1)
        total = first.get("total_count")
        if type(total) is not int or total < 0:
            raise ValueError(f"{endpoint}: no total_count")
        count = max(1, -(-total // size))
        if self.calls + count - 1 > self.cap:
            raise ValueError(
                f"{endpoint}: {count} pages, past the {self.cap}-page read budget"
                " after a hosted rerun (a later run attempt lists every attempt's"
                " jobs); re-queue the group"
            )
        rows = list(first[field])
        for number in range(2, count + 1):
            rows += self.page(endpoint, number)[field]
        return rows


def run_attempt(environ):
    """This run attempt (GITHUB_RUN_ATTEMPT), or None outside Actions."""
    value = environ.get("GITHUB_RUN_ATTEMPT", "")
    return int(value) if value.isdigit() and int(value) >= 1 else None


def unsettled(legs, prefix, jobs, artifacts, attempt, suffix=""):
    """The planned producers the listings do not show yet.

    A producer is shown once its job is listed as finished in this attempt
    (every attempt lists every job: a job it did not re-run appears as a copy)
    and its artifact is listed. Without a known attempt, its latest job counts.
    """
    missing = []
    for key, leg in legs.items():
        name = f"{prefix}{leg['name']} shard {leg['group']}{suffix}"
        listed = jobs.get(name, [])
        if attempt:
            current = [job for job in listed if job.get("run_attempt") == attempt]
        else:
            current = sorted(listed, key=lambda job: job.get("run_attempt") or 0)[-1:]
        if not current or not all(
            job.get("started_at") and job.get("completed_at") for job in current
        ):
            missing.append(f"job {name!r}")
        elif any(job.get("conclusion") != "success" for job in current):
            # The verdict fails on an unsuccessful producer whatever else is
            # listed, so waiting for its artifact cannot change it.
            continue
        listed_artifacts = artifacts.get(key, [])
        if current:
            # Another attempt's artifact of the same name is not this one.
            listed_artifacts = shard_artifacts(listed_artifacts, current[-1])
        if not listed_artifacts:
            missing.append(f"artifact {key}")
    return missing


def listings(
    root, legs, prefix, attempt, *, pause=None, suffix="", pauses=None, reader=None
):
    """(jobs by name, collected-ids artifacts by name, producers still unlisted).
    Read again after each of `pauses` (default SETTLE_PAUSES) while a
    producer is unlisted, with `reader` (default pages, which retries)."""
    read = reader or pages
    for wait in (*(SETTLE_PAUSES if pauses is None else pauses), None):
        jobs = collections.defaultdict(list)
        for job in read(f"{root}/jobs?filter=all&per_page={JOBS_PAGE_SIZE}", "jobs"):
            jobs[job["name"]].append(job)
        artifacts = collections.defaultdict(list)
        for artifact in read(root + "/artifacts?per_page=100", "artifacts"):
            if artifact["name"].startswith("collected-ids-"):
                artifacts[artifact["name"]].append(artifact)
        missing = unsettled(legs, prefix, jobs, artifacts, attempt, suffix)
        if not missing or wait is None:
            return jobs, artifacts, missing
        sys.stdout.write(
            f"The run's listings do not show {', '.join(missing)} yet;"
            f" reading them again in {wait} s\n"
        )
        (pause or time.sleep)(wait)
    raise AssertionError("unreachable")


def download_artifact(artifact, repo, *, run=None, pause=None, clock=None):
    """The artifact's bytes, matching its digest. A download cut short does not
    match it, so it is fetched again from scratch, in the same retry budget as
    any other transient failure (never a second loop around it), then fails
    closed."""
    digest = artifact["digest"]

    def mismatch(raw):
        if digest != "sha256:" + hashlib.sha256(raw).hexdigest():
            return f"digest mismatch for artifact {artifact['id']}"
        return None

    return gh_api(
        [f"repos/{repo}/actions/artifacts/{int(artifact['id'])}/zip"],
        parse_json=False,
        check=mismatch,
        run=run,
        pause=pause,
        clock=clock,
    )


def verify_artifact(artifact, repo):
    raw = download_artifact(artifact, repo)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = set(archive.namelist())
        receipt = json.loads(archive.read("receipt.json"))
        records = [
            json.loads(line) for line in archive.read("terminal.jsonl").splitlines()
        ]
        if "terminal-retry.jsonl" in names:
            records = apply_retries(
                records,
                [
                    json.loads(line)
                    for line in archive.read("terminal-retry.jsonl").splitlines()
                ],
            )
        has_plan = "shard-plan.sha256" in names
        has_shared = "collected-ids-shared.txt" in names
        if has_shared and not has_plan:
            raise ValueError("collected-ids-shared.txt without shard-plan.sha256")
        if has_plan:
            if not has_shared:
                raise ValueError("shard-plan.sha256 without collected-ids-shared.txt")
            plan_sha = archive.read("shard-plan.sha256").decode("utf-8").strip()
            if not _HEX64.fullmatch(plan_sha):
                raise ValueError("invalid shard-plan.sha256")
            shared_sha = hashlib.sha256(
                archive.read("collected-ids-shared.txt")
            ).hexdigest()
            collection = ("plan", plan_sha, shared_sha)
            if archive.read("inventory-exit.txt") != b"0\n":
                raise ValueError(
                    f"eligible inventory failed for {receipt['suite']}/{receipt['group']}"
                )
            inventory = json.loads(archive.read("eligible.json"))
        else:
            collection = hashlib.sha256(archive.read("collected-ids.txt")).hexdigest()
            inventory = None
            if receipt["group"] == 1:
                if archive.read("inventory-exit.txt") != b"0\n":
                    raise ValueError(
                        f"eligible inventory failed for {receipt['suite']}"
                    )
                inventory = json.loads(archive.read("eligible.json"))
    return receipt, records, collection, inventory


def job_prefix(environ):
    """How this run's job names are prefixed: "<caller job> / " when called.

    A caller passes it (Retarget proof: "retarget-backend / "). Without one,
    today's names hold: queue runs call backend-ci through the job named
    "backend", and direct runs have no prefix.
    """
    prefix = environ.get("BACKEND_JOB_PREFIX", "")
    if prefix:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.-]* / ", prefix):
            raise ValueError(f"invalid job prefix {prefix!r}")
        return prefix
    return "backend / " if environ["GITHUB_EVENT_NAME"] == "merge_group" else ""


# Where the shard jobs ran. The hosted job (test) runs in this run under the
# caller's names. On the GCE pool they run in a separate "Backend GCE shards"
# run (backend-queue-gce.yml), dispatched for merge groups only, whose job
# named "backend" calls the trusted shard workflow: their names are always
# "backend / <suite> shard <n>", the same names the hosted shards have in a
# merge group.
GCE_SHARD_PREFIX = "backend / "


def shard_prefix(environ):
    """How the shard jobs that produced the receipts are named."""
    runner = environ.get("BACKEND_SHARD_RUNNER", "") or "hosted"
    if runner == "hosted":
        return job_prefix(environ)
    if runner == "gce":
        caller = environ.get("BACKEND_JOB_PREFIX")
        if environ["GITHUB_EVENT_NAME"] != "merge_group" or caller:
            raise ValueError("GCE shards serve upstream merge groups only")
        return GCE_SHARD_PREFIX
    raise ValueError(f"invalid shard runner {runner!r}")


def shard_run(environ):
    """(run ID, attempt) of the run whose jobs produced the receipts: this run
    and attempt for hosted shards, the GCE shard run's for the GCE pool."""
    runner = environ.get("BACKEND_SHARD_RUNNER", "") or "hosted"
    if runner != "gce":
        return environ["GITHUB_RUN_ID"], run_attempt(environ)
    run_id = environ.get("BACKEND_SHARD_RUN_ID", "")
    attempt = environ.get("BACKEND_SHARD_RUN_ATTEMPT", "")
    named = re.fullmatch(r"[1-9][0-9]{0,19}", run_id)
    numbered = re.fullmatch(r"[1-9][0-9]{0,3}", attempt)
    if not named or not numbered:
        raise ValueError("the GCE shard run is not named")
    if run_id == environ["GITHUB_RUN_ID"]:
        raise ValueError("the GCE shard run cannot be this run")
    return run_id, int(attempt)


# A GCE shard whose runner was proven lost (spot preemption) ran again in this
# run, on GitHub-hosted runners (backend-ci.yml gce-rerun), under the
# caller's names plus this suffix.
RERUN_SUFFIX = " (hosted rerun)"


def rerun_keys(environ, wanted):
    """The collected-ids keys of the shards re-run hosted in this run after
    their GCE runner was lost (BACKEND_SHARD_RERUN: that rerun's matrix), or
    none. Only the GCE leg has them, and only planned shards."""
    raw = environ.get("BACKEND_SHARD_RERUN", "")
    if not raw:
        return set()
    if (environ.get("BACKEND_SHARD_RUNNER", "") or "hosted") != "gce":
        raise ValueError("a hosted rerun follows the GCE leg only")
    legs = json.loads(raw)["include"]
    keys = {f"collected-ids-{leg['suite']}-{leg['group']}" for leg in legs}
    if not keys or len(keys) != len(legs) or not keys <= wanted.keys():
        raise ValueError("invalid hosted rerun plan")
    return keys


def verify_run():
    run_id, repo = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_REPOSITORY"]
    root = f"repos/{repo}/actions/runs/{run_id}"
    legs = json.loads(os.environ["SHARDS"])["include"]
    wanted = {f"collected-ids-{leg['suite']}-{leg['group']}": leg for leg in legs}
    if not wanted or len(wanted) != len(legs):
        raise ValueError("empty or duplicated matrix")
    prefix = shard_prefix(os.environ)
    # Listings, producers and receipts belong to the run that ran the shards;
    # the rule-expiry date stays this run's (every attempt shares it).
    producer_run, attempt = shard_run(os.environ)
    shard_root = f"repos/{repo}/actions/runs/{producer_run}"
    # Shards re-run hosted after their GCE runner was lost: their producer is
    # this run's "(hosted rerun)" job, every other shard's the GCE run's.
    rerun = rerun_keys(os.environ, wanted)
    pool = {key: leg for key, leg in wanted.items() if key not in rerun}
    by_job, by_name, unlisted = listings(shard_root, pool, prefix, attempt)
    sources = dict.fromkeys(pool, (producer_run, prefix, "", by_job, by_name))
    own_unlisted = []
    if rerun:
        own_prefix = job_prefix(os.environ)
        time.sleep(RERUN_LISTING_WAIT)
        # One read, counted and capped: a 403, a 429 or any failure stops it.
        own_jobs, own_names, own_unlisted = listings(
            root,
            {key: wanted[key] for key in rerun},
            own_prefix,
            run_attempt(os.environ),
            suffix=RERUN_SUFFIX,
            pauses=RERUN_SETTLE_PAUSES,
            reader=CappedPages(RERUN_PAGE_CAP),
        )
        sources.update(
            dict.fromkeys(
                rerun, (run_id, own_prefix, RERUN_SUFFIX, own_jobs, own_names)
            )
        )
    problems = []
    if unlisted:
        problems.append(
            f"after {sum(SETTLE_PAUSES)} s of reading, the run's listings still"
            f" do not show {', '.join(unlisted)}"
        )
    if own_unlisted:
        problems.append(
            f"read once, {RERUN_LISTING_WAIT} s after the hosted rerun, this run's"
            f" listings do not show {', '.join(own_unlisted)}"
        )
    # Rule expiry is judged on the run's creation date, which every attempt of
    # the run shares: re-running only this job cannot change the verdict.
    try:
        today = run_date(root)
    except (
        OSError,
        subprocess.CalledProcessError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        problems.append(f"the run date is unavailable: {exc}")
        today = None
    if rerun:
        # The GCE run may still list a lost shard's record; this run lists
        # exactly the reruns'.
        whole = pool.keys() <= set(by_name) <= wanted.keys()
        if not whole or set(own_names) != rerun:
            problems.append(
                "the runs do not have exactly one artifact per planned shard"
            )
    elif set(by_name) != wanted.keys():
        problems.append("the run does not have exactly one artifact per planned shard")
    plan_digest = hashlib.sha256(os.environ["SHARDS"].encode()).hexdigest()
    suite_counts = collections.Counter(leg["suite"] for leg in legs)
    shared_inputs = set()
    suite_collections = collections.defaultdict(set)
    expected_parts = collections.defaultdict(list)
    expected = {}
    outcomes = collections.defaultdict(list)
    skips = []
    kinds = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as workers:
        # Only count observations from authentic receipts of the latest
        # producers. A failed leg may have evidence, but can never qualify.
        futures = {}
        for key, leg in wanted.items():
            suite, group = leg["suite"], leg["group"]
            source_run, naming, suffix, jobs_by_name, artifacts_by_name = sources[key]
            name = f"{naming}{leg['name']} shard {group}{suffix}"
            try:
                latest, producer = producer_attempt(jobs_by_name.get(name, []), name)
            except ValueError as exc:
                problems.append(str(exc))
                continue
            if latest["conclusion"] != "success":
                problems.append(f"unsuccessful producer for {suite}/{group}")
            # Strict within the producing attempt: exactly one artifact.
            produced = shard_artifacts(artifacts_by_name.get(key, []), latest)
            if key in artifacts_by_name and len(produced) != 1:
                problems.append(
                    f"{suite}/{group}: {len(produced)} artifacts from the producing"
                    f" attempt {producer}, not exactly one"
                )
            if len(produced) == 1:
                artifact = produced[0]
                futures[workers.submit(verify_artifact, artifact, repo)] = (
                    artifact,
                    {**latest, "producer_attempt": producer},
                    suite,
                    group,
                    source_run,
                )
        for future, (artifact, job, suite, group, source_run) in futures.items():
            try:
                receipt, rows, collection, inventory = future.result()
                if (
                    not rows
                    or receipt["suite"] != suite
                    or receipt["group"] != group
                    or receipt["run"] != source_run
                    or receipt["sha"] != os.environ["GITHUB_SHA"]
                    or receipt["attempt"] != job["producer_attempt"]
                    or receipt["matrix"] != plan_digest
                ):
                    raise ValueError(
                        f"absent or superseded producer for {suite}/{group}"
                    )
                if (
                    not all(
                        re.fullmatch("[0-9a-f]{64}", receipt[k])
                        for k in ("durations", "temporal")
                    )
                    or not receipt["db"]
                    or not re.fullmatch("oss|[0-9a-f]{40}", receipt["ee"])
                ):
                    raise ValueError("incomplete dependency identities")
                if inventory is not None and malformed_inventory(inventory):
                    # One validation at ingest: a malformed row marks this suite
                    # partial and never reaches the skip evidence below.
                    raise ValueError("malformed inventory row")
                observed = runtime_skips(rows)
            except (
                ValueError,
                TypeError,
                KeyError,
                OSError,
                subprocess.CalledProcessError,
                zipfile.BadZipFile,
            ) as exc:
                problems.append(f"{suite}/{group}: {exc}")
                continue
            runs = "oss" if receipt["ee"] == "oss" else "internal"
            kinds.add(runs)
            skips.extend(
                {"suite": suite, "group": group, "runs": runs, **row}
                for row in observed
            )
            shared_inputs.add(
                (
                    receipt["ee"],
                    receipt["db"],
                    receipt["durations"],
                    receipt["temporal"],
                )
            )
            suite_collections[suite].add(collection)
            if inventory is not None:
                expected_parts[suite].append((group, inventory))
            outcomes[suite].extend(rows)
            sys.stdout.write(
                f"{suite}/{group}: attempt {job['producer_attempt']}, artifact {artifact['id']} {artifact['digest']}\n"
            )
    for suite, parts in expected_parts.items():
        expected[suite] = [
            row for _, inv in sorted(parts, key=lambda pair: pair[0]) for row in inv
        ]
    if not problems:
        try:
            if len(shared_inputs) != 1 or any(
                len(collections_seen) != 1
                for collections_seen in suite_collections.values()
            ):
                raise ValueError(
                    "shards disagree on inputs or collection order; rerun all jobs"
                )
            for suite, collections_seen in suite_collections.items():
                only = next(iter(collections_seen))
                parts = expected_parts.get(suite, [])
                if isinstance(only, tuple):
                    if len(parts) != suite_counts[suite]:
                        raise ValueError(
                            f"{suite}: expected {suite_counts[suite]} shard inventories, got {len(parts)}"
                        )
                elif [group for group, _ in parts] != [1]:
                    raise ValueError(f"{suite}: missing group 1 eligible inventory")
            all_ids = [
                key for inventory in expected.values() for key, _, _ in inventory
            ]
            if len(all_ids) != len(set(all_ids)):
                raise ValueError("suites have overlapping inventories")
            for suite, rows in outcomes.items():
                check_terminals(expected[suite], rows)
        except (KeyError, ValueError, TypeError) as exc:
            problems.append(str(exc))
    bind_to_inventory(skips, expected)
    report_runtime_skips(
        skips,
        partial=bool(problems),
        enforce=os.environ.get("BACKEND_ENFORCE_RUNTIME_SKIPS") == "true",
        report_path=Path(os.environ["RUNNER_TEMP"]) / "backend-runtime-skips.json",
        summary_path=os.environ["GITHUB_STEP_SUMMARY"],
        runs=tuple(sorted(kinds)) or RUNS,
        inventory_files={
            label.split("::", 1)[0]
            for inventory in expected.values()
            for _, label, _ in inventory
        },
        collected=collections.Counter(
            label.split("::", 1)[0]
            for inventory in expected.values()
            for _, label, _ in inventory
        ),
        today=today,
    )
    if problems:
        raise ValueError("; ".join(problems))


if __name__ == "__main__":
    if sys.argv[1:] == ["--terminal"]:
        retry_deadline = time.monotonic() + API_RETRY_CUTOFF_SECONDS
        verify_run()
    else:
        sys.exit(main(sys.argv))
