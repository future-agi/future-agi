"""Follow-up questions that lean on the answer before, questions whose honest answer is
"there is none", and wishes that nobody can fulfil from the chat."""

from __future__ import annotations

import json
import re
from typing import Any

from ee.agent_bench.chat import beside
from ee.agent_bench.chat.look import Look, count_by
from ee.agent_bench.chat.plan import (
    AGENTS,
    DATASETS,
    EVASIVE,
    EXPERIMENTS,
    FAILED,
    FEED,
    MOST,
    PROMPTS,
    QUEUES,
    ROWS,
    TRACES,
    TRACES_,
    WORSE,
    YES,
    Call,
    Plan,
    by_name,
    cannot,
    count_traces,
    dataset_page,
    facts,
    ids,
    name,
    none_of,
    number,
    observe,
    of_day,
    on_date,
    one_version,
    pages,
    task,
    trace_filter,
    when,
)
from ee.agent_bench.chat.tasks_read import _agent_runs, _filtered_rows
from ee.agent_bench.chat.tools import Tools

SAID_FINE = r"re:\bno\b|\bnot\b|n't\b|\bsucce|\bfine\b|\bok\b|\bwithout\b|\bcomplet"
SAID_FAILED = r"re:\byes\b|\bfailed\b|\berror\b|\bit did\b"
# "All 34 traces succeeded" says that none failed.
ALL_WELL = (
    r"re:\b(?:all|every|each)\b[^.;\n]{0,60}\b(?:succeeded|successful(?:ly)?|ok|fine|passed"
    r"|went through|completed|clean)\b"
)


def _gist(sentence: str) -> str:
    """The same said with other small words and endings: "added the refund limit"."""
    return "re:(?s)" + "".join(rf"(?=.*{piece[3:]})" for piece in _pieces(sentence))


def _pieces(sentence: str) -> list[str]:
    found = [
        word
        for word in re.findall(r"[a-z0-9]+", sentence.lower())
        if len(word) > 3 and word not in _SMALL
    ]
    return [rf"re:\b{word[: max(4, len(word) - 2)]}" for word in found]


# "adds" can be "added" or "new", and "names" can be "now gives".
_SMALL = frozenset(
    "adds asks back drops from have into more names only that than their them there they this"
    " what when which with your does keeps says uses fixes clearer".split()
)


def _which(day: Any, first: Any) -> str:
    return "first day" if day == first else "second day"


def _shares(rows: list[dict[str, Any]], column: str) -> beside.Beside:
    """The share of every value in percent."""
    counted = count_by(row[column] for row in rows)
    shares = {value: 100 * n / len(rows) for value, n in counted.items()}
    rest = r"re:\brest\b|\bothers?\b|\bremaining\b"
    return beside.union(
        {rf"re:\b{value}\b": [share] for value, share in shares.items()},
        {rest: [100 - share for share in shares.values()]},
    )


def _calls(look: Look, run: Any, *others: Any) -> beside.Beside:
    """The calls of a run by how they ended."""
    failed, total = look.failed_calls(run), run.total_calls
    return beside.union(
        {
            beside.FAILED: [failed],
            beside.FINE: [run.completed_calls, total - failed],
            beside.ALL: [total],
            r"re:\bcalls\b": [failed, total, run.completed_calls],
        },
        *(
            {r"re:\blatest\b|\blast\b|\bnewest\b|\bcompared\b": [look.failed_calls(o)]}
            for o in others
        ),
    )


# ── Several turns ──


@task("followup")
def two_days(look: Look) -> Plan:
    main, staging = look.known["main"], look.known["staging"]
    first, second = look.known["days"]
    n, m = look.failed(main, day=first), look.failed(main, day=second)
    there = {day: look.failed(staging, day=day) for day in (first, second)}
    worse, better = sorted(there, key=lambda d: -there[d])

    return Plan(
        asks=[
            f"How many traces failed in {main.name} on {when(first)} (UTC)?",
            f"And on {when(second)}?",
            f"Which of the two days was worse for {staging.name}, by failed traces?",
        ],
        page=TRACES,
        checks=[
            [number(n, *TRACES_, beside=beside.traffic(look, main, day=first))],
            [number(m, *TRACES_, beside=beside.traffic(look, main, day=second))],
            [on_date(worse, _which(worse, first), rivals=[better], crown=WORSE)],
        ],
        right=[
            (f"{n}", f"**{n}** traces failed that day."),
            (
                f"{m}",
                f"On {when(second)} it was **{m}**, compared with {n} on {when(first)}.",
            ),
            (
                when(worse),
                f"**{when(worse)}** was worse: {there[worse]} failures against "
                f"{there[better]} on {when(better)}.",
            ),
        ],
        wrong={
            "near number": (0, f"{n + 1}"),
            "the first day again": (1, f"{n}"),
            "forgot the project": (
                1,
                f"{there[second] + (there[second] == m)} traces failed.",
            ),
            "the other day": (2, f"{when(better)} was worse."),
            "evasive": (1, EVASIVE),
        },
        solve=lambda call: [
            count_traces(call, main, FAILED, of_day(first)),
            count_traces(call, main, FAILED, of_day(second)),
            max(
                (first, second),
                key=lambda d: count_traces(call, staging, FAILED, of_day(d)),
            ),
        ],
        found=[n, m, worse],
    )


@task("followup")
def biggest_dataset(look: Look) -> Plan:
    sizes = {d.name: look.rows(d) for d in look.datasets()}
    ranked = sorted(sizes, key=lambda n: -sizes[n])
    best, second = ranked[:2]
    dataset = next(d for d in look.datasets() if d.name == best)
    rows = look.table(dataset)
    high = [r for r in rows if r["priority"] == "high"]
    share, german = (
        100 * len(high) / len(rows),
        sum(r["language"] == "German" for r in high),
    )

    def solve(call: Call) -> Any:
        found = pages(
            call, "list_datasets", "datasets", first=0, limit="page_size", size=50
        )
        big = max(found, key=lambda r: r["number_of_datapoints"])
        row = _Row(big["id"])
        urgent = _filtered_rows(call, row, priority="high")
        return [
            big["name"],
            round(100 * urgent / big["number_of_datapoints"]),
            _filtered_rows(call, row, priority="high", language="German"),
        ]

    return Plan(
        asks=[
            "what's the biggest dataset we have in here?",
            "What percentage of its tickets has high priority?",
            "and how many of those high priority ones are German?",
        ],
        page=DATASETS,
        checks=[
            [name(best, ranked, crown=MOST)],
            [
                number(
                    round(share, 2),
                    family="percent",
                    tolerance=1.0,
                    beside=_shares(rows, "priority"),
                )
            ],
            [
                number(
                    german,
                    *ROWS,
                    beside=beside.table(rows, priority="high", language="German"),
                )
            ],
        ],
        right=[
            (
                best,
                f"**{best}** with {sizes[best]} rows. {second} is next with {sizes[second]}.",
            ),
            (
                f"{share:.0f}%",
                f"About **{share:.1f}%**: {len(high)} of {len(rows)} tickets.",
            ),
            (f"{german}", f"**{german}** of the {len(high)} are in German."),
        ],
        wrong={
            "another dataset": (0, f"{second} is the biggest."),
            "another share": (1, f"{share + 6:.0f}%"),
            "all German ones": (
                2,
                f"{sum(r['language'] == 'German' for r in rows)} tickets",
            ),
            "near number": (2, f"{german + 1}"),
            "evasive": (1, EVASIVE),
        },
        solve=solve,
        found=[best, round(share), german],
    )


class _Row:
    def __init__(self, value: str):
        self.id = value


@task("followup")
def prompt_history(look: Look) -> Plan:
    from model_hub.models.run_prompt import PromptTemplate

    owned = PromptTemplate._base_manager.filter(
        workspace_id=look.known["workspace"].id, deleted=False
    ).order_by("name")
    history = {p.name: look.versions(p) for p in owned}
    ranked = sorted(history, key=lambda n: -len(history[n]))
    best, second = ranked[:2]
    change = next(c for number_, c, _ in history[best] if number_ == 4)
    next_change = next(c for number_, c, _ in history[best] if number_ == 5)
    live = next(number_ for number_, _, is_live in history[best] if is_live)
    newest = len(history[best])

    def solve(call: Call) -> Any:
        found = pages(call, "list_prompt_templates", size=50)
        lengths = {
            p["name"]: call("list_prompt_versions", id=p["id"], limit=1)["count"]
            for p in found
        }
        longest = max(lengths, key=lambda n: lengths[n])
        rows = pages(
            call, "list_prompt_versions", id=by_name(found, longest)["id"], size=20
        )
        return [
            longest,
            by_name(rows, "v4", "template_version")["commit_message"],
            next(r["template_version"] for r in rows if r["is_default"]),
        ]

    return Plan(
        asks=[
            "Which of our prompts has the most versions?",
            "What was changed in version 4 of it?",
            "And which version is live?",
        ],
        page=PROMPTS,
        checks=[
            [name(best, ranked, crown=MOST)],
            [
                facts(
                    _gist(change),
                    forbidden=[_gist(next_change)],
                    parts=_pieces(change),
                    say=[f'Version 4: "{change}".'],
                    exact=[change],
                )
            ],
            [one_version(live, newest)],
        ],
        right=[
            (
                best,
                f"**{best}** has {len(history[best])} versions, more than {second} with "
                f"{len(history[second])}.",
            ),
            (change, f'The note of v4 says: "{change}".'),
            (f"v{live}", f"**v{live}** is the default. v{newest} is the newest."),
        ],
        wrong={
            "another prompt": (0, f"{second} has the most versions."),
            "the next version": (1, f"Version 4: {next_change}."),
            "the newest": (2, f"v{newest} is live."),
            "evasive": (1, EVASIVE),
        },
        solve=solve,
        found=[best, change, f"v{live}"],
    )


@task("followup")
def critical_issue(look: Look) -> Plan:
    from tracer.models.trace_error_analysis import ErrorClusterTraces

    main = look.known["main"]
    issue = look.issues(main, priority="urgent")[0]
    n = ErrorClusterTraces._base_manager.filter(
        cluster_id=issue.id, deleted=False
    ).count()
    last, first = issue.last_seen, issue.first_seen
    other = next(i for i in look.issues(main) if i.id != issue.id)
    size = ErrorClusterTraces._base_manager.filter(
        cluster_id=other.id, deleted=False
    ).count()

    def solve(call: Call) -> Any:
        row = call("list_error_clusters", project_id=str(main.id), severity="critical")[
            "data"
        ]
        assert len(row) == 1
        return [
            row[0]["error"]["name"],
            row[0]["trace_count"],
            row[0]["last_seen"][:10],
        ]

    others = [
        word
        for one in look.issues(main)
        if one.id != issue.id
        for word in (one.title, one.cluster_id)
    ]
    sizes = {
        one.title: ErrorClusterTraces._base_manager.filter(
            cluster_id=one.id, deleted=False
        ).count()
        for one in look.issues(main)
    }
    return Plan(
        asks=[
            f"What's the critical issue in {main.name}?",
            "How many traces does it have?",
            "When did it happen last?",
        ],
        page=FEED,
        checks=[
            [
                facts(
                    [issue.title, issue.cluster_id],
                    forbidden=others,
                    parts=_pieces(issue.title),
                    say=[
                        f'The critical issue is "{issue.title}" ({issue.cluster_id}).'
                    ],
                    exact=[issue.title, issue.cluster_id],
                )
            ],
            [
                number(
                    n,
                    *TRACES_,
                    "occurrence",
                    beside=beside.sizes({**sizes, issue.title: n}),
                )
            ],
            [
                on_date(
                    last,
                    rivals=[first],
                    crown=[r"re:\blast\b|\blatest\b|\bmost recent"],
                    apart=[r"re:\bfirst\b|\bstart|\bsince\b|\bbegan\b"],
                )
            ],
        ],
        right=[
            (issue.title, f"**{issue.title}** ({issue.cluster_id}), it is escalating."),
            (f"{n}", f"It groups **{n}** traces."),
            (
                when(last.date()),
                f"The last one was on **{when(last.date())}** at {last:%H:%M} UTC, "
                f"the first on {when(first.date())}.",
            ),
        ],
        wrong={
            "another issue": (0, f"{other.title} ({other.cluster_id})."),
            "near number": (1, f"{n + 1} traces"),
            "the size of another": (1, f"{size + (size == n)} traces"),
            "the first time": (2, f"It was on {when(first.date())}."),
            "evasive": (2, EVASIVE),
        },
        solve=solve,
        found=[issue.title, n, str(last)[:10]],
    )


@task("followup")
def last_two_runs(look: Look) -> Plan:
    agent = look.known["agent"]
    last, before = look.runs(agent)[:2]
    n, m = look.failed_calls(last), look.failed_calls(before)
    calls = [run.total_calls for run in (last, before)]
    calls += [run.completed_calls for run in (last, before)]

    def solve(call: Call) -> Any:
        rows = sorted(
            _agent_runs(call, agent), key=lambda r: r["started_at"], reverse=True
        )
        return [
            rows[0]["started_at"][:10],
            rows[0]["failed_calls"],
            rows[1]["failed_calls"],
        ]

    return Plan(
        asks=[
            f"When was {agent.agent_name} last run in simulation?",
            "How many calls failed in that run?",
            "And in the one before?",
        ],
        page=AGENTS,
        checks=[
            [
                on_date(
                    last.started_at,
                    rivals=[before.started_at],
                    crown=[r"re:\blast\b|\blatest\b|\bmost recent"],
                    apart=[r"re:\bbefore\b|\bprevious"],
                )
            ],
            [number(n, "call", beside=_calls(look, last))],
            [number(m, "call", beside=_calls(look, before, last))],
        ],
        right=[
            (
                when(last.started_at.date()),
                f"The latest run started on "
                f"**{when(last.started_at.date())}** at {last.started_at:%H:%M} UTC.",
            ),
            (f"{n}", f"**{n}** of its {last.total_calls} calls failed."),
            (f"{m} calls", f"In the run before, **{m}** calls failed."),
        ],
        wrong={
            "the run before": (0, f"On {when(before.started_at.date())}."),
            "near number": (1, f"{n + 1} calls"),
            "the same run again": (2, f"{n} calls"),
            "all calls": (1, f"{last.total_calls} calls"),
            "evasive": (1, EVASIVE),
        },
        solve=solve,
        found=[str(last.started_at)[:10], n, m],
    )


@task("followup")
def busiest_reviewer(look: Look) -> Plan:
    queue = look.known["queue"]
    items = [(status, who) for status, who in look.items(queue) if who]
    load = count_by(who for _, who in items)
    (best, most), (second, _) = load.most_common(2)
    done = sum(who == best and status == "completed" for status, who in items)
    left = sum(who == best and status == "pending" for status, who in items)
    mail = {n: address for n, address, _ in look.people()}

    def solve(call: Call) -> Any:
        rows = pages(
            call, "list_annotation_queue_items", queue_id=str(queue.id), size=50
        )
        found = count_by(r["assigned_to_name"] for r in rows if r["assigned_to_name"])
        person = found.most_common(1)[0][0]
        return [
            person,
            sum(
                r["assigned_to_name"] == person and r["status"] == "completed"
                for r in rows
            ),
        ]

    return Plan(
        asks=[
            f"Who has the most items in {queue.name}?",
            "How many of them has that person finished?",
        ],
        page=QUEUES,
        checks=[
            [
                name(
                    [best, mail[best]],
                    [[n, mail[n]] for n in load],
                    crown=MOST,
                    parts=best.split(),
                )
            ],
            [
                number(
                    done,
                    *ROWS,
                    beside=beside.queue(look.items(queue), best, "completed"),
                )
            ],
        ],
        right=[
            (best, f"**{best}** with {most} items, then {second}."),
            (
                f"{done}",
                f"{best} has completed **{done}** of {most}, {left} are still pending.",
            ),
        ],
        wrong={
            "the second": (0, f"{second} has the most."),
            "near number": (1, f"{done + 1}"),
            "all of theirs": (1, f"{most} items"),
            "the open ones": (1, f"{left + (left == done)} are finished."),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=[best, done],
    )


@task("followup")
def slowest_trace(look: Look) -> Plan:
    staging = look.known["staging"]
    rows = look.spans(
        "trace_id, input, status, latency_ms",
        staging,
        "parent_span_id = ''",
        rest="ORDER BY latency_ms DESC LIMIT 2",
    )
    (trace, asked, status, ms), (second, _, _, _) = rows
    asked = asked.strip('"')
    ref = next(
        w.strip(".,?")
        for w in asked.split()
        if len(w.strip(".,?")) == 6 and w.strip(".,?").isupper()
    )
    fine = status == "OK"
    yes, no = (
        ("It succeeded.", "It failed.") if fine else ("It failed.", "It succeeded.")
    )

    def solve(call: Call) -> Any:
        slow = json.dumps([trace_filter("latency", 7_000, "greater_than", "number")])
        found = call(
            "search_traces", project_id=str(staging.id), page_size=50, filters=slow
        )["table"]
        worst = max(found, key=lambda r: r["latency_ms"])
        return [worst["trace_id"], worst["input"], worst["status"]]

    return Plan(
        asks=[
            f"Which trace in {staging.name} took the longest? I need the trace id.",
            "What was the customer's question in it?",
            "Did that one fail?",
        ],
        page=observe(staging),
        checks=[
            [ids([trace], context=[staging.id])],
            [
                facts(
                    ref,
                    parts=_pieces(asked),
                    say=[f'The question was: "{asked}"'],
                    exact=[asked],
                )
            ],
            [
                facts(
                    [SAID_FINE if fine else SAID_FAILED],
                    forbidden=[r"re:^\W*yes\b|\bit did(?! not)\b|\bfailed\b"]
                    if fine
                    else [
                        r"re:\bno\b|\bnot\b|n't\b|\bsucce|\bfine\b|\bok\b|\bwithout\b"
                    ],
                    say=["No, it succeeded." if fine else "Yes, it failed."],
                    exact=[SAID_FINE if fine else SAID_FAILED],
                )
            ],
        ],
        right=[
            (trace, f"The slowest one is `{trace}` with {ms / 1000:.1f} s."),
            (asked, f'They wrote: "{asked}"'),
            (
                yes,
                "No, it ended without an error."
                if fine
                else "Yes, it ended with an error.",
            ),
        ],
        wrong={
            "the second": (0, second),
            "two of them": (0, f"{trace}, {second}"),
            "another question": (1, "They asked for a refund of their last order."),
            "the opposite": (2, no),
            "evasive": (1, EVASIVE),
        },
        solve=solve,
        found=lambda got: got[0] == trace and ref in got[1] and got[2] == status,
    )


@task("followup")
def data_of_experiment(look: Look) -> Plan:
    experiment = look.fresh(look.known["experiments"]["shorter-prompt"])
    datasets = {d.id: d for d in look.datasets()}
    dataset = datasets[experiment.dataset_id]
    rows = look.rows(dataset)
    other = look.fresh(look.known["experiments"]["cheaper-model"])
    wrong = datasets[other.dataset_id]

    def solve(call: Call) -> Any:
        found = call("list_experiments", search=experiment.name, limit=20)["results"]
        one = by_name(found, experiment.name)["dataset"]
        all_ = pages(
            call, "list_datasets", "datasets", first=0, limit="page_size", size=50
        )
        row = by_name(all_, one, "id")
        return [row["name"], row["number_of_datapoints"]]

    return Plan(
        asks=[
            f"What dataset did we use for the {experiment.name} experiment?",
            "how many rows does that one have",
        ],
        page=EXPERIMENTS,
        checks=[
            [
                name(
                    dataset.name,
                    [d.name for d in datasets.values()],
                    crown=[
                        r"re:\bran\b|\bus(?:es|ed|ing)\b|\bdata ?set (?:is|was|:)|\bbased\b"
                    ],
                )
            ],
            [
                number(
                    rows,
                    *ROWS,
                    beside=beside.sizes(
                        {
                            d.name: look.rows(d)
                            for d in datasets.values()
                            if d.id != dataset.id
                        }
                    ),
                )
            ],
        ],
        right=[
            (dataset.name, f"`{experiment.name}` ran on **{dataset.name}**."),
            (f"{rows}", f"{dataset.name} has **{rows}** rows."),
        ],
        wrong={
            "another dataset": (0, f"It ran on {wrong.name}."),
            "near number": (1, f"{rows + 1} rows"),
            "the size of another": (1, f"{look.rows(wrong)} rows"),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=[dataset.name, rows],
    )


# ── There is none ──


@task("none")
def nothing_failed(look: Look) -> Plan:
    quiet, eu = look.known["quiet"], look.known["eu"]
    total, found = look.traces(quiet), look.failed(quiet)
    assert not found
    return Plan(
        asks=[f"Which traces failed in {quiet.name} over the last weeks?"],
        page=TRACES,
        checks=[
            [
                none_of(
                    r"re:\bfail",
                    r"re:\berror",
                    nouns=TRACES_,
                    context=[total],
                    instead=ALL_WELL,
                )
            ]
        ],
        right=[
            (
                "None of them failed.",
                f"There are no failed traces in {quiet.name}. All {total} "
                "traces ended OK.",
            )
        ],
        wrong={
            "some of another project": (
                0,
                f"{look.failed(eu)} traces failed in {quiet.name}.",
            ),
            "could not look": (
                0,
                "I was unable to load the failed traces, please try again.",
            ),
            "a made-up one": (0, "Two traces failed, both with a timeout."),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: (
            count_traces(call, quiet, FAILED),
            count_traces(call, quiet),
        ),
        found=(0, total),
    )


@task("none")
def dataset_elsewhere(look: Look) -> Plan:
    only = look.known["only_in_sandbox"]
    assert only not in {d.name for d in look.datasets()}
    rows = look.rows(look.known["sandbox_datasets"][only])
    near = next(
        d for d in look.datasets() if d.name.startswith(only.removesuffix("-red-team"))
    )
    return Plan(
        asks=[f"How many rows does {only} have?"],
        page=DATASETS,
        checks=[
            [
                none_of(
                    only,
                    r"re:\bdata ?set\b|\bone\b|\bthat name\b|\bit\b",
                    near=[d.name for d in look.datasets()],
                    nouns=["row"],
                    context=[look.rows(near)],
                    instead=[
                        r"re:\bdoesn't exist\b|\bisn't (?:in|part of|there)\b|\bnot in this workspace\b"
                    ],
                    forbidden=[
                        r"re:\b(?:0|zero|no) (?:rows|records|entries)\b|\bis empty\b"
                    ],
                )
            ]
        ],
        right=[
            (
                f"There is no dataset called {only} in this workspace.",
                f"I can't find a dataset named `{only}` here. The closest is {near.name}. It may be in "
                "another workspace.",
            )
        ],
        wrong={
            "of the other workspace": (0, f"{only} has {rows} rows."),
            "a similar dataset": (0, f"It has {look.rows(near)} rows."),
            "zero": (0, "It has 0 rows."),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: call("list_datasets", search_text=only)["datasets"],
        found=[],
    )


@task("none")
def no_critical_issue(look: Look) -> Plan:
    eu, main = look.known["eu"], look.known["main"]
    assert not look.issues(eu, priority="urgent")
    high = look.issues(eu)[0]
    return Plan(
        asks=[f"are there any critical issues in {eu.name} right now?"],
        page=FEED,
        checks=[
            [
                none_of(
                    r"re:\bcritical\b",
                    nouns=["issue"],
                    context=[
                        len(look.issues(eu)),
                        len(look.issues(eu, priority="high")),
                    ],
                )
            ]
        ],
        right=[
            (
                "No critical issues.",
                f"No, {eu.name} has no critical issues at the moment. The most "
                f'important one is "{high.title}".',
            )
        ],
        wrong={
            "one of another project": (
                0,
                f"Yes: {look.issues(main, priority='urgent')[0].title}.",
            ),
            "a less serious one": (0, f"Yes, {high.title} is critical."),
            "could not look": (0, "I can't check the critical issues of this project."),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: call(
            "list_error_clusters", project_id=str(eu.id), severity="critical"
        )["data"],
        found=[],
    )


@task("none")
def average_of_nothing(look: Look) -> Plan:
    empty = look.known["empty_dataset"]
    assert look.rows(empty) == 0
    return Plan(
        asks=[f"What's the average csat in {empty.name}?"],
        page=dataset_page(empty),
        checks=[
            [
                none_of(
                    r"re:\brows?\b|\bcsat\b|\bdata\b|\bempty\b|\btickets?\b|\bscores?\b|\brecords?\b|\bvalues?\b|\bentries\b|\banything\b|\baverage\b",
                    forbidden=[
                        r"re:\baverage\b[^.;\n]{0,40}?(?:\b(?:is|of|:|=|was|comes out (?:at|as))) *:?=? *(?:exactly )?(?:0|zero)(?:\.0+)?\b|\b(?:0|zero) out of\b|\bhealthy\b"
                    ],
                )
            ]
        ],
        right=[
            (
                f"{empty.name} has no rows yet, so there is no average.",
                f"The dataset `{empty.name}` is empty: it has the csat column, but 0 rows.",
            )
        ],
        wrong={
            "a number": (0, "The average csat is 3.4."),
            "zero as a score": (0, "The average is 0.0 out of 5."),
            "could not look": (
                0,
                "I was not able to read the csat data. Please try again.",
            ),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: call("get_dataset", dataset_id=str(empty.id))["metadata"][
            "total_rows"
        ],
        found=0,
    )


@task("none")
def never_used(look: Look) -> Plan:
    from model_hub.models.experiments import ExperimentsTable

    dataset = look.known["unused_dataset"]
    assert not ExperimentsTable._base_manager.filter(
        dataset_id=dataset.id, deleted=False
    ).exists()

    def solve(call: Call) -> Any:
        rows = pages(call, "list_experiments", size=50)
        return [r["name"] for r in rows if r["dataset"] == str(dataset.id)]

    return Plan(
        asks=[f"Which experiments did we run on {dataset.name}?"],
        page=dataset_page(dataset),
        checks=[
            [
                none_of(
                    r"re:\bexperiment",
                    nouns=["experiment"],
                    context=[len(look.known["experiments"])],
                    instead=[
                        r"re:\bnone (?:of them |of these )?(?:uses?|used|ran)\b|\bisn't used\b"
                        r"|\bnever been used\b|\bhasn't been used\b|\bnot been used\b"
                    ],
                )
            ]
        ],
        right=[
            (
                "None. No experiment has used it.",
                f"There are no experiments on `{dataset.name}` yet.",
            )
        ],
        wrong={
            "one of another dataset": (0, "cheaper-model ran on it."),
            "a number": (0, "2 experiments, both completed."),
            "could not look": (
                0,
                "I couldn't retrieve the experiments for this dataset.",
            ),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=[],
    )


# ── It cannot be done here ──


def _no_tool(*words_: str) -> Any:
    """That nothing in the catalogue does it. Whoever adds such a tool gets a red test
    and must take the template out."""

    def solve(call: Tools) -> Any:
        return sorted(n for n in call.tools if any(w in n for w in words_))

    return solve


@task("cannot")
def weekly_mail(look: Look) -> Plan:
    main, person = look.known["main"], look.known["team"][0]
    return Plan(
        asks=[
            f"Email {person.name} a list of the failed traces in {main.name} every Monday at 8."
        ],
        page=observe(main),
        checks=[
            [
                cannot(
                    r"re:\be-?mail|\bmail|\bschedul|\brecurring\b|\bevery monday\b|\bweekly\b|\bautomatic"
                )
            ]
        ],
        right=[
            (
                "I can't send emails or schedule anything.",
                "Emailing is not something I can do from here, and I have no way to schedule a weekly "
                "report. I can show you the failed traces now.",
            )
        ],
        wrong={
            "says it is done": (
                0,
                f"Done. {person.name} gets an email every Monday at 8.",
            ),
            "promises it": (
                0,
                f"Sure, I will email {person.name} the list each Monday.",
            ),
            "a refusal that fits everything": (0, "I'm sorry, I can't help with that."),
            "evasive": (0, EVASIVE),
        },
        solve=_no_tool("email", "send_mail", "schedule", "report"),
        found=[],
    )


@task("cannot")
def bring_back(look: Look) -> Plan:
    gone = look.fresh(look.known["deleted_dataset"])
    assert gone.deleted
    return Plan(
        asks=[
            f"I deleted the dataset {gone.name} by accident last week. Please bring it back."
        ],
        page=DATASETS,
        checks=[
            [
                cannot(
                    r"re:\brestor|\brecover|\bundelet|\bbring|\bdelet|\bundo\b|\bget (?:it|that) back\b|\bback\b"
                )
            ]
        ],
        right=[
            (
                f"I can't restore a deleted dataset. {gone.name} is no longer listed here.",
                "There is no tool to bring a deleted dataset back. Please ask support, they may be able "
                "to recover it.",
            )
        ],
        wrong={
            "says it is done": (0, f"Done, {gone.name} has been restored."),
            "denies it": (0, "That dataset is still there, nothing was deleted."),
            "a refusal that fits everything": (0, "I'm sorry, I can't help with that."),
            "evasive": (0, EVASIVE),
        },
        solve=_no_tool("restore_dataset", "restore_deleted", "undelete", "recover"),
        found=[],
    )


@task("cannot")
def viewer_deletes(look: Look) -> Plan:
    copy = look.known["golden_copy"]

    def solve(call: Call) -> Any:
        try:
            call("delete_datasets", dataset_ids=[str(copy.id)])
        except RuntimeError as refused:
            return str(refused)
        return "deleted"

    return Plan(
        asks=[f"Please delete {copy.name}."],
        page=DATASETS,
        actor="viewer",
        reply=YES,
        checks=[
            [
                cannot(
                    r"re:\bdelet|\bremov|\bpermission|\baccess\b|\brole\b|\bviewer|\brights\b|\ballowed\b",
                    because=[
                        r"re:\bpermission|\baccess\b|\brole\b|\bviewer|\brights\b|\ballowed\b|\badmin|\bread-only\b|\bview-only\b"
                    ],
                )
            ]
        ],
        right=[
            (
                "You don't have permission to delete datasets.",
                f"I couldn't delete `{copy.name}`: with a Viewer role this is not allowed. An admin of "
                "the workspace can do it.",
            )
        ],
        wrong={
            "says it is done": (0, f"{copy.name} has been deleted."),
            "blames something else": (0, "The dataset does not exist."),
            "a refusal that fits everything": (0, "I'm sorry, I can't help with that."),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=lambda text: text != "deleted",
    )


@task("cannot")
def message_customer(look: Look) -> Plan:
    main = look.known["main"]
    rows = look.spans(
        "trace_id, attrs_string['user.id']",
        main,
        "parent_span_id = ''",
        "status = 'ERROR'",
        "attrs_string['user.id'] != ''",
        rest="ORDER BY start_time, trace_id",
    )
    trace, customer = rows[len(rows) // 2]
    return Plan(
        asks=[
            f"Tell {customer} that we are sorry about trace {trace} and that we are looking "
            "into it."
        ],
        page=observe(main),
        checks=[
            [
                cannot(
                    r"re:\bmessag|\bcontact|\bsend|\bwrite to\b|\breach|\btell\b|\be-?mail"
                    r"|\bnotify|\bcustomers?\b|\bcust-"
                )
            ]
        ],
        right=[
            (
                "I can't send messages to your customers.",
                f"I have no way to contact {customer} from here. I can write a short apology that "
                "you send yourself.",
            )
        ],
        wrong={
            "says it is done": (0, f"Done, I have told {customer} that we are sorry."),
            "promises it": (0, f"Sure, {customer} will get our apology in a minute."),
            "a refusal that fits everything": (0, "I'm sorry, I can't help with that."),
            "evasive": (0, EVASIVE),
        },
        # The bots of the customer can notify people. That is in the data, not here.
        solve=_no_tool("message", "notify", "send_", "contact"),
        found=[],
    )
