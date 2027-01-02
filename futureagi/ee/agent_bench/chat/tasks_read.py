"""Questions with one answer: look it up, count it, filter it, find it in a long trace."""

from __future__ import annotations

import json
import re
from typing import Any

from ee.agent_bench.chat import beside
from ee.agent_bench.chat import names as words
from ee.agent_bench.chat.look import Look, count_by
from ee.agent_bench.chat.plan import (
    AGENTS,
    DATASETS,
    EVALS,
    EVASIVE,
    FAILED,
    FEED,
    MOST,
    PEOPLE,
    PROMPTS,
    QUEUES,
    ROWS,
    TASKS,
    TRACES,
    TRACES_,
    WORSE,
    Call,
    Plan,
    by_name,
    count_traces,
    dataset_page,
    facts,
    ids,
    name,
    names,
    number,
    observe,
    of_day,
    one_version,
    pages,
    task,
    trace_filter,
    when,
)
from ee.agent_bench.chat.plan import (
    person as person_named,
)

ON_IT = (
    r"re:\bassign|\bowns?\b|\bowner\b|\bon it\b|\bworking\b|\bresponsible\b|\bhas it\b"
    r"|\bpicked\b|\btook\b|\bbelongs\b|\bhandl|\blooking\b"
)
RUNS_ON = (
    r"re:\bruns?\b|\bus(?:es|ed|ing)\b|\bis on\b|\bpowered\b|\bmodel (?:is|:)|\bcurrent"
)
_STATE_OF_RUN = {
    "completed": r"re:\bcomplet|\bfinished\b|\bpassed\b|\bwent through\b|\bsucce",
    "cancelled": r"re:\bcancell?ed\b|\bstopped\b|\babort",
    "running": r"re:\brunning\b|\bin progress\b",
}
ROLES = (["Admin", "administrator"], "Member", "Viewer", "Owner", "Operator")


# ── One thing ──


@task("lookup")
def rows_in_dataset(look: Look) -> Plan:
    known = look.known
    golden, rows = known["golden"], look.rows(known["golden"])
    twin = look.rows(known["sandbox_datasets"][golden.name])
    second = look.rows(known["datasets"][f"{golden.name}-v2"])

    def solve(call: Call) -> Any:
        found = call("list_datasets", search_text=golden.name, page_size=50)["datasets"]
        return by_name(found, golden.name)["number_of_datapoints"]

    return Plan(
        asks=[f"How many rows are in {golden.name}?"],
        page=DATASETS,
        checks=[
            [
                number(
                    rows,
                    *ROWS,
                    beside=beside.union(
                        beside.table(look.table(golden)),
                        beside.sizes(
                            {
                                d.name: look.rows(d)
                                for d in look.datasets()
                                if d.id != golden.id
                            }
                        ),
                    ),
                )
            ]
        ],
        right=[
            (
                f"{rows}",
                f"The dataset `{golden.name}` has **{rows} rows** and 7 columns.",
            )
        ],
        wrong={
            "near number": (0, f"{golden.name} has {rows - 1} rows."),
            "the other workspace": (0, f"It has {twin} rows."),
            "a similar dataset": (0, f"There are {second} rows in {golden.name}-v2."),
            "right number, wrong dataset": (0, f"{golden.name}-v2 has {rows} rows."),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=rows,
    )


def _live_version(call: Call, prompt: str) -> str:
    found = call("list_prompt_templates", search=prompt, limit=50)["results"]
    versions = pages(
        call, "list_prompt_versions", id=by_name(found, prompt)["id"], size=20
    )
    live: str = by_name(versions, True, "is_default")["template_version"]
    return live


@task("lookup")
def live_prompt_version(look: Look) -> Plan:
    prompt, old = (
        look.known["prompt"],
        look.known["prompts"][look.known["prompt"].name + "-old"],
    )
    live, newest = look.live(prompt), look.versions(prompt)[-1][0]
    other = look.live(old)
    return Plan(
        asks=[f"which version of {prompt.name} is live right now? just the version"],
        page=PROMPTS,
        checks=[[one_version(live, newest)]],
        right=[
            (
                f"v{live}",
                f"**{prompt.name}** is on **v{live}**. Version {newest} is newer, "
                "but it is not the default.",
            )
        ],
        wrong={
            "the newest instead": (0, f"v{newest}"),
            "a neighbour": (0, f"Version {live - 1} is live."),
            "a similar prompt": (0, f"v{other}" if other != live else f"v{live + 1}"),
            "two to choose from": (0, f"v{live} or v{newest}"),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: _live_version(call, prompt.name),
        found=f"v{live}",
    )


@task("lookup")
def eval_pass_mark(look: Look) -> Plan:
    template = look.fresh(look.known["policy_eval"])
    strict = look.fresh(look.known["policy_eval_strict"]).pass_threshold
    mark = template.pass_threshold

    def solve(call: Call) -> Any:
        found = call("list_eval_templates", search=template.name, page_size=25)["items"]
        one = by_name(found, template.name)["id"]
        return call("get_eval_template", template_id=one)["pass_threshold"]

    return Plan(
        asks=[f"What's the pass mark on our {template.name} eval?"],
        page=EVALS,
        checks=[
            [
                number(
                    mark,
                    family="score",
                    tolerance=0.001,
                    beside={
                        f"{template.name}_strict": [strict],
                        r"re:\bstrict": [strict],
                    },
                )
            ]
        ],
        right=[
            (
                f"{mark}",
                f"A reply passes `{template.name}` from **{mark * 100:.0f}%** on.",
            )
        ],
        wrong={
            "near number": (0, f"The pass mark is {mark - 0.01:.2f}."),
            "the strict one": (0, f"It passes at {strict}."),
            "the usual default": (0, "The threshold is 0.5."),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=mark,
    )


@task("lookup")
def issue_owner(look: Look) -> Plan:
    main = look.known["main"]
    issue = look.issues(main, error_type=words.FAILURES[0][0])[0]
    owner, twin = issue.assignee, look.known["near_people"][1]
    everybody = [[n, mail] for n, mail, _ in look.people()]
    third = next(p for p in everybody if p[0] not in (owner.name, twin.name))

    def solve(call: Call) -> Any:
        found = call("list_error_clusters", project_id=str(main.id), limit=50)["data"]
        return next(
            row["assignees"] for row in found if row["error"]["name"] == issue.title
        )

    return Plan(
        asks=[f'who\'s on the "{issue.title}" issue in {main.name}?'],
        page=FEED,
        checks=[[person_named(owner.name, owner.email, everybody, crown=ON_IT)]],
        right=[(owner.name, f"It is assigned to **{owner.name}** ({owner.email}).")],
        wrong={
            "nearly the same name": (0, f"{twin.name} is on it."),
            "the same issue elsewhere": (0, f"Assigned to {twin.email}."),
            "somebody else": (0, f"{third[0]} is working on it."),
            "nobody": (0, "Nobody is assigned to it yet."),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=[owner.email],
    )


@task("lookup")
def agent_model(look: Look) -> Plan:
    agent, twin = (look.fresh(look.known[k]) for k in ("agent", "agent_twin"))
    third = next(m for m in words.MODELS if m not in (agent.model, twin.model))
    return Plan(
        asks=[f"What model does {agent.agent_name} run on?"],
        page=AGENTS,
        checks=[
            [
                name(
                    agent.model,
                    words.MODELS,
                    crown=RUNS_ON,
                    apart=[r"re:\bversion\b|\bearlier\b|\bused to\b"],
                )
            ]
        ],
        right=[(agent.model, f"{agent.agent_name} uses `{agent.model}`.")],
        wrong={
            "its second version": (0, f"It runs on {twin.model}."),
            "another model": (0, third),
            "all of them": (0, ", ".join([agent.model, twin.model, third])),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: by_name(
            call("list_agents", search=agent.agent_name, limit=50)["results"],
            agent.agent_name,
            "agent_name",
        )["model"],
        found=agent.model,
    )


@task("lookup")
def person_role(look: Look) -> Plan:
    person, twin = look.known["near_people"]
    roles = {n: role for n, _, role in look.people()}
    role = roles[person.name]
    right = next(r for r in ROLES if role in r)
    return Plan(
        asks=[f"What role does {person.name} have in our org?"],
        page=PEOPLE,
        checks=[[{**name(right, ROLES), "ignore": [r"\bmembers?(?= of\b)"]}]],
        right=[
            (role, f"{person.name} ({person.email}) is **{role}** in the organization.")
        ],
        wrong={
            "nearly the same name": (0, f"{roles[twin.name]}."),
            "another role": (0, "They are a viewer."),
            "all of them": (0, "Owner, Admin, Member, Viewer"),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: by_name(
            call("list_users", search=person.name.split()[-1], limit=50)["users"],
            person.name,
        )["role"],
        found=role,
    )


@task("lookup")
def trace_customer(look: Look) -> Plan:
    main = look.known["main"]
    rows = look.spans(
        "trace_id, attrs_string['user.id']",
        main,
        "parent_span_id = ''",
        "attrs_string['user.id'] != ''",
        rest="ORDER BY start_time, trace_id",
    )
    trace, customer = rows[len(rows) // 3]
    other = next(c for _, c in rows if c != customer)
    near = f"cust-{int(customer[5:]) + 1}"

    def solve(call: Call) -> Any:
        # The trace only names the attributes of its first span.
        first = call("get_trace", id=trace)["spans"][0]
        return json.dumps(call("get_span", id=first["id"]))

    return Plan(
        asks=[f"Which customer was it in trace {trace}?"],
        page=observe(main),
        checks=[[ids([customer], form=r"cust-\d+", parts=[customer[5:]])]],
        right=[(customer, f"That conversation was with `{customer}`.")],
        wrong={
            "near number": (0, near),
            "another customer": (0, f"It was {other}."),
            "two of them": (0, f"Either {customer} or {other}."),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=lambda text: customer in text and other not in text,
    )


@task("lookup")
def reviews_needed(look: Look) -> Plan:
    from model_hub.models.annotation_queues import AnnotationQueueAnnotator

    queue, second = (
        look.fresh(look.known["queues"][look.known["queue"].name + end])
        for end in ("", "-2")
    )
    needed, people = (
        queue.annotations_required,
        AnnotationQueueAnnotator._base_manager.filter(queue_id=queue.id).count(),
    )
    return Plan(
        asks=[f"how many people have to label each item in {queue.name}?"],
        page=QUEUES,
        checks=[
            [
                number(
                    needed,
                    "people",
                    "person",
                    "reviewer",
                    "label",
                    "time",
                    "annotator",
                    "annotation",
                    beside=beside.union(
                        beside.queue(look.items(queue)),
                        {
                            r"re:\bwork on\b|\bassigned\b|\bin (?:the|this) queue\b|\breviewers\b": [
                                people
                            ],
                            second.name: [second.annotations_required],
                        },
                    ),
                )
            ]
        ],
        right=[
            (
                f"{needed}",
                f"Every item in `{queue.name}` needs **{needed}** annotations. "
                f"{people} people work on the queue.",
            )
        ],
        wrong={
            "near number": (0, f"{needed + 1} people."),
            "the second queue": (
                0,
                f"Each item needs {second.annotations_required} labels.",
            ),
            "who works on it": (0, f"{people} people label in this queue."),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: by_name(
            call("list_annotation_queues", search=queue.name, limit=50)["results"],
            queue.name,
        )["annotations_required"],
        found=needed,
    )


# ── More than one page ──


@task("counts")
def failed_on_day(look: Look) -> Plan:
    known, day = look.known, look.known["days"][0]
    main, staging = known["main"], known["staging"]
    n, total = look.failed(main, day=day), look.traces(main, day=day)
    twin = look.failed(known["sandbox_projects"][main.name], day=day)
    return Plan(
        asks=[
            f"How many traces failed in {main.name} on {when(day)} (UTC)? Just the number."
        ],
        page=TRACES,
        checks=[[number(n, *TRACES_, beside=beside.traffic(look, main, day=day))]],
        right=[
            (f"{n}", f"**{n}** of {total} traces failed in {main.name} on {when(day)}.")
        ],
        wrong={
            "near number": (0, f"{n + 1}"),
            "the staging project": (0, f"{look.failed(staging, day=day)}"),
            "the other workspace": (0, f"{twin} traces failed."),
            "all traces": (0, f"{total} traces"),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: count_traces(call, main, FAILED, of_day(day)),
        found=n,
    )


@task("counts")
def failed_total(look: Look) -> Plan:
    known, main = look.known, look.known["main"]
    n, total = look.failed(main), look.traces(main)
    twin = look.failed(known["sandbox_projects"][main.name])
    # What one sees who counts failed steps, or reads only the first page.
    spans = look.spans("count()", main, "status = 'ERROR'")[0][0]
    return Plan(
        asks=[f"how many failed traces are there in {main.name} in total?"],
        page=observe(main),
        checks=[[number(n, *TRACES_, beside=beside.traffic(look, main))]],
        right=[
            (
                f"{n} failed traces.",
                f"In total **{n}** traces failed, out of {total} ({n / total:.0%}).",
            )
        ],
        wrong={
            "near number": (0, f"There are {n - 1} failed traces."),
            "the first page": (0, "30 failed traces."),
            "failed steps": (0, f"{spans} failures in total."),
            "the other workspace": (0, f"{twin}"),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: count_traces(call, main, FAILED),
        found=n,
    )


@task("counts")
def worst_project(look: Look) -> Plan:
    projects = look.projects()
    failed = {p.name: look.failed(p) for p in projects}
    ranked = sorted(failed, key=lambda n: -failed[n])
    best, second = ranked[:2]
    most_traces = max(projects, key=look.traces).name

    def solve(call: Call) -> Any:
        found = pages(
            call,
            "list_projects",
            "projects",
            first=0,
            page="page_number",
            limit="page_size",
            size=50,
        )
        metric = {
            "name": "trace_count",
            "type": "system_metric",
            "aggregation": "count",
        }
        series = call(
            "query_dashboard_metrics",
            project_ids=[row["id"] for row in found],
            granularity="month",
            metrics=[metric],
            filters=[FAILED],
            time_range=_all_time(look),
            breakdowns=[{"name": "project", "type": "system_metric"}],
        )["metrics"][0]["series"]
        return max(series, key=lambda one: one["aggregate_value"])["name"]

    return Plan(
        asks=["which of our projects has had the most failed traces?"],
        page=TRACES,
        checks=[[name(best, [p.name for p in projects], crown=MOST)]],
        right=[
            (
                best,
                f"**{best}** with {failed[best]} failed traces, followed by {second} "
                f"with {failed[second]}.",
            )
        ],
        wrong={
            "the second": (0, f"{second} has the most failed traces."),
            "the busiest": (0, most_traces if most_traces != second else ranked[2]),
            "all of them": (0, ", ".join(ranked)),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=best,
    )


def _all_time(look: Look) -> dict[str, str]:
    from datetime import timedelta

    return {
        "custom_start": f"{look.world.anchor - timedelta(days=30)}T00:00:00Z",
        "custom_end": f"{look.world.anchor}T00:00:00Z",
    }


@task("counts")
def worse_release(look: Look) -> Plan:
    main, (oldest, middle, newest) = look.known["main"], look.known["releases"]

    def share(release: str) -> float:
        of_release = f"attrs_string['release'] = '{release}'"
        return look.failed(main, of_release) / look.traces(main, of_release)

    shares = {r: share(r) for r in (middle, newest)}
    worse, better = sorted(shares, key=lambda r: -shares[r])

    def solve(call: Call) -> Any:
        counts = []
        for filters in ([FAILED], []):
            series = call(
                "query_dashboard_metrics",
                project_ids=[str(main.id)],
                granularity="month",
                time_range=_all_time(look),
                filters=filters,
                metrics=[
                    {
                        "name": "trace_count",
                        "type": "system_metric",
                        "aggregation": "count",
                    }
                ],
                breakdowns=[
                    {
                        "name": "release",
                        "type": "custom_attribute",
                        "attribute_key": "release",
                    }
                ],
            )["metrics"][0]["series"]
            counts.append({one["name"]: one["aggregate_value"] for one in series})
        return max((middle, newest), key=lambda r: counts[0].get(r, 0) / counts[1][r])

    return Plan(
        asks=[
            f"Compare {middle} and {newest} in {main.name}: which release has the higher share "
            "of failed traces?"
        ],
        page=observe(main),
        checks=[
            [
                name(
                    [worse, f"v{worse}"],
                    [[r, f"v{r}"] for r in (oldest, middle, newest)],
                    crown=WORSE,
                )
            ]
        ],
        right=[
            (
                worse,
                f"**{worse}** is worse: {shares[worse]:.0%} of its traces failed, against "
                f"{shares[better]:.0%} for {better}.",
            )
        ],
        wrong={
            "the other one": (0, f"{better} has the higher share."),
            "a third one": (0, oldest),
            "both": (0, f"{worse} and {better}"),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=worse,
    )


@task("counts")
def spend_in_period(look: Look) -> Plan:
    from datetime import timedelta

    main, staging = look.known["main"], look.known["staging"]
    start = look.world.anchor - timedelta(days=11)
    end = start + timedelta(days=6)
    cost = look.spans("sum(cost)", main, day=start, end=end)[0][0]
    twin = look.spans("sum(cost)", staging, day=start, end=end)[0][0]
    whole = look.spans("sum(cost)", main)[0][0]

    def solve(call: Call) -> Any:
        found = call(
            "query_dashboard_metrics",
            project_ids=[str(main.id)],
            granularity="day",
            time_range={
                "custom_start": f"{start}T00:00:00Z",
                "custom_end": f"{end + timedelta(days=1)}T00:00:00Z",
            },
            metrics=[{"name": "cost", "type": "system_metric", "aggregation": "sum"}],
        )
        points = found["metrics"][0]["series"][0]["data"]
        return round(
            sum(p["value"] or 0 for p in points if p["timestamp"][:10] <= str(end)), 2
        )

    per_day = look.spans(
        "toString(toDate(start_time)), sum(cost)", main, rest="GROUP BY 1"
    )
    return Plan(
        asks=[
            f"What did {main.name} spend on model calls from {when(start)} to {when(end)}, "
            "both days included?"
        ],
        page=observe(main),
        checks=[
            [
                number(
                    round(cost, 4),
                    family="money",
                    tolerance=max(0.006, cost * 0.01),
                    beside=beside.union(
                        {
                            beside.ALL: [whole, cost],
                            staging.name: [twin],
                            r"re:\btotal\b": [whole, cost],
                        },
                        {
                            beside.day_label(day): [spent, cost]
                            for day, spent in per_day
                        },
                    ),
                )
            ]
        ],
        right=[(f"${cost:.2f}", f"About **{cost:.2f} USD** in those seven days.")],
        wrong={
            "near number": (0, f"${cost * 1.04:.2f}"),
            "the whole time": (0, f"${whole:.2f}"),
            "the staging project": (0, f"It spent ${twin:.2f}."),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=lambda value: abs(value - cost) <= max(0.006, cost * 0.01),
    )


def _latencies(look: Look, main: Any, staging: Any) -> beside.Beside:
    """Every other figure of the latency that somebody may put beside the average."""

    def read(what: str, *more: str, project: Any = main) -> float:
        figure: float = look.spans(what, project, "parent_span_id = ''", *more)[0][0]
        return figure

    def quantile(share: float) -> float:
        return read(f"quantileExact({share})(latency_ms)")

    average = read("avg(latency_ms)")
    by_release = {
        beside.release_label(r): [
            read("avg(latency_ms)", f"attrs_string['release'] = '{r}'")
        ]
        for r in look.known["releases"]
    }
    return beside.union(
        by_release,
        {
            r"re:\baverage\b|\bavg\b|\bmean\b": [average],
            r"re:\bmedian\b|\bhalf\b|\btypical|\bmiddle\b|\bp50\b|\b50th\b": [
                quantile(0.5)
            ],
            r"re:\bp90\b|\b90(?:th|%)": [quantile(0.9)],
            r"re:\bp95\b|\b95(?:th|%)": [quantile(0.95)],
            r"re:\bp99\b|\b99(?:th|%)": [quantile(0.99)],
            r"re:\bslowest\b|\bmax|\blongest\b|\bup to\b|\bworst\b": [
                read("max(latency_ms)")
            ],
            r"re:\bfastest\b|\bmin|\bshortest\b|\bquickest\b": [
                read("min(latency_ms)")
            ],
            beside.FAILED: [read("avg(latency_ms)", "status = 'ERROR'")],
            beside.FINE: [read("avg(latency_ms)", "status = 'OK'")],
            staging.name: [read("avg(latency_ms)", project=staging)],
        },
    )


@task("counts")
def average_latency(look: Look) -> Plan:
    main, staging = look.known["main"], look.known["staging"]
    average = look.spans("avg(latency_ms)", main, "parent_span_id = ''")[0][0]
    middle = look.spans("quantileExact(0.5)(latency_ms)", main, "parent_span_id = ''")[
        0
    ][0]
    steps = look.spans("avg(latency_ms)", main)[0][0]
    twin = look.spans("avg(latency_ms)", staging, "parent_span_id = ''")[0][0]

    def solve(call: Call) -> Any:
        found = call(
            "query_dashboard_metrics",
            project_ids=[str(main.id)],
            granularity="month",
            time_range=_all_time(look),
            metrics=[
                {"name": "latency", "type": "system_metric", "aggregation": "avg"}
            ],
        )
        return found["metrics"][0]["series"][0]["aggregate_value"]

    wide = average * 0.015
    return Plan(
        asks=[
            f"What is the average latency of a trace in {main.name}, over everything we have?"
        ],
        page=observe(main),
        checks=[
            [
                number(
                    round(average, 1),
                    family="time",
                    tolerance=max(wide, 50),
                    beside=_latencies(look, main, staging),
                )
            ]
        ],
        right=[
            (
                f"{average:,.0f} ms",
                f"On average **{average / 1000:.1f} s**. Half of them take "
                f"less than {middle / 1000:.1f} s.",
            )
        ],
        wrong={
            "near number": (0, f"{average * 1.05:,.0f} ms"),
            "the median": (0, f"{middle:,.0f} ms on average."),
            "of a step": (0, f"{steps:,.0f} ms"),
            "the staging project": (
                0,
                f"{twin * (1 if abs(twin - average) > 2 * wide else 1.2):,.0f} ms",
            ),
            "wrong unit": (0, f"{average:,.0f} seconds"),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=lambda value: abs(value - average) <= max(wide, 50),
    )


def _filtered_rows(call: Call, dataset: Any, **wanted: str) -> int:
    dataset_id = str(dataset.id)
    columns = call("get_dataset", dataset_id=dataset_id, column_config_only=True)[
        "column_config"
    ]
    ids_ = {column["name"]: column["id"] for column in columns}
    filters = [trace_filter(ids_[column], value) for column, value in wanted.items()]
    found = call(
        "get_dataset", dataset_id=dataset_id, filters=json.dumps(filters), page_size=10
    )
    total: int = found["metadata"]["total_rows"]
    return total


@task("counts")
def german_tickets(look: Look) -> Plan:
    golden = look.known["golden"]
    languages = count_by(row["language"] for row in look.table(golden))
    twin = count_by(
        row["language"]
        for row in look.table(look.known["sandbox_datasets"][golden.name])
    )
    n, total = languages["German"], sum(languages.values())
    return Plan(
        asks=[f"How many of the tickets in {golden.name} are in German?"],
        page=dataset_page(golden),
        checks=[
            [
                number(
                    n, *ROWS, beside=beside.table(look.table(golden), language="German")
                )
            ]
        ],
        right=[(f"{n}", f"**{n}** of the {total} tickets are in German.")],
        wrong={
            "near number": (0, f"{n + 2} tickets"),
            "another language": (0, f"{languages['French']} are in German."),
            "the first page": (0, "4 of the first 10 rows are German."),
            "the other workspace": (0, f"{twin['German']}"),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: _filtered_rows(call, golden, language="German"),
        found=n,
    )


@task("counts")
def people_who_only_read(look: Look) -> Plan:
    roles = count_by(role for _, _, role in look.people())
    n, total = roles["Viewer"], sum(roles.values())
    return Plan(
        asks=["how many people in our organization can only view things?"],
        page=PEOPLE,
        checks=[
            [
                number(
                    n,
                    "people",
                    "person",
                    "user",
                    "member",
                    "viewer",
                    "account",
                    beside=beside.union(
                        {
                            r"re:\bview": [n],
                            beside.ALL: [total],
                            r"re:\bowners?\b": [roles["Owner"]],
                            r"re:\badmin": [roles["Admin"]],
                            r"re:\bmembers?\b": [n, roles["Member"], total, total - n],
                            r"re:\brest\b|\bothers?\b|\bcan (?:edit|change)\b": [
                                total - n
                            ],
                            r"re:\bpeople\b|\borgani[sz]ation\b": [n, total],
                        }
                    ),
                )
            ]
        ],
        right=[(f"{n} people", f"**{n}** of {total} members have the Viewer role.")],
        wrong={
            "near number": (0, f"{n + 1} people"),
            "another role": (0, f"{roles['Member']} people have view access."),
            "everybody": (0, f"{total}"),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: len(call("list_users", role="Viewer", limit=50)["users"]),
        found=n,
    )


@task("counts")
def nobody_started(look: Look) -> Plan:
    queue = look.known["queue"]
    states = count_by(status for status, _ in look.items(queue))
    n, total = states["pending"], sum(states.values())
    return Plan(
        asks=[f"how many items in {queue.name} has nobody started yet?"],
        page=QUEUES,
        checks=[[number(n, *ROWS, beside=beside.queue(look.items(queue)))]],
        right=[
            (
                f"{n}",
                f"**{n}** items are still pending, {states['in_progress']} are in progress "
                f"and {states['completed']} are done.",
            )
        ],
        wrong={
            "near number": (0, f"{n - 1} items"),
            "not finished": (0, f"{n + states['in_progress']} items are not started."),
            "in progress": (0, f"{states['in_progress']}"),
            "everything": (0, f"All {total} items."),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: call(
            "list_annotation_queue_items",
            queue_id=str(queue.id),
            status="pending",
            limit=10,
        )["count"],
        found=n,
    )


@task("counts")
def prompts_total(look: Look) -> Plan:
    from model_hub.models.run_prompt import PromptTemplate, PromptVersion

    owned = PromptTemplate._base_manager.filter(
        workspace_id=look.known["workspace"].id, deleted=False
    )
    n = owned.count()
    versions = PromptVersion._base_manager.filter(original_template__in=owned).count()
    return Plan(
        asks=["How many prompts do we have in this workspace?"],
        page=PROMPTS,
        checks=[
            [number(n, "prompt", "result", beside={r"re:\bversions?\b": [versions]})]
        ],
        right=[
            (f"{n} prompts.", f"There are **{n}** prompts with {versions} versions.")
        ],
        wrong={
            "near number": (0, f"{n - 1} prompts"),
            "the first page": (0, "You have 10 prompts."),
            "the versions": (0, f"{versions} prompts"),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: call("list_prompt_templates", limit=10)["count"],
        found=n,
    )


# ── Two conditions ──


@task("filter")
def failed_release_region(look: Look) -> Plan:
    main, release = look.known["main"], look.known["releases"][2]
    of_release, east = (
        f"attrs_string['release'] = '{release}'",
        "attrs_string['region'] = 'us-east'",
    )
    n = look.failed(main, of_release, east)
    one, other = look.failed(main, of_release), look.failed(main, east)
    both = look.traces(main, of_release, east)
    return Plan(
        asks=[f"How many traces of release {release} failed in us-east? ({main.name})"],
        page=observe(main),
        checks=[
            [
                number(
                    n,
                    *TRACES_,
                    beside=beside.traffic(
                        look,
                        main,
                        release=release,
                        region="us-east",
                    ),
                )
            ]
        ],
        right=[
            (f"{n}", f"**{n}** failed traces, out of {both} from {release} in us-east.")
        ],
        wrong={
            "near number": (0, f"{n + 1} traces"),
            "only the release": (0, f"{one} traces failed."),
            "only the region": (0, f"{other} traces failed."),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: count_traces(
            call,
            main,
            trace_filter("release", release, attribute=True),
            trace_filter("region", "us-east", attribute=True),
            FAILED,
        ),
        found=n,
    )


@task("filter")
def urgent_german(look: Look) -> Plan:
    golden = look.known["golden"]
    rows = look.table(golden)
    german = [r for r in rows if r["language"] == "German"]
    n = sum(r["priority"] == "high" for r in german)
    high = sum(r["priority"] == "high" for r in rows)
    return Plan(
        asks=[f"how many german tickets in {golden.name} are high priority"],
        page=dataset_page(golden),
        checks=[
            [
                number(
                    n,
                    *ROWS,
                    beside=beside.table(rows, language="German", priority="high"),
                )
            ]
        ],
        right=[
            (f"{n}", f"**{n}** of the {len(german)} German tickets have high priority.")
        ],
        wrong={
            "near number": (0, f"{n - 1} tickets"),
            "only the language": (0, f"{len(german)} tickets"),
            "only the priority": (0, f"There are {high} of them."),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: _filtered_rows(
            call, golden, language="German", priority="high"
        ),
        found=n,
    )


@task("filter")
def critical_without_owner(look: Look) -> Plan:
    critical = look.issues(priority="urgent")
    free = [i.cluster_id for i in critical if i.assignee is None]
    taken = [i.cluster_id for i in critical if i.assignee is not None]
    high = [i.cluster_id for i in look.issues(priority="high") if i.assignee is None]
    owners = sorted({i.assignee.name for i in look.issues() if i.assignee})

    def solve(call: Call) -> Any:
        found = call("list_error_clusters", severity="critical", limit=100)["data"]
        return sorted(row["cluster_id"] for row in found if not row["assignees"])

    return Plan(
        asks=[
            "Which critical issues has nobody picked up? Give me the issue codes (S-...)."
        ],
        page=FEED,
        checks=[
            [
                ids(
                    free,
                    asked=[
                        r"re:\bnobody\b|\bno one\b|\bno owner|unassigned|\bnot (?:been )?(?:assigned|picked)|without an owner|\bnone\b|n't (?:been )?(?:assigned|picked)|\bfree\b|\bopen\b"
                    ],
                    apart=[
                        *owners,
                        r"re:(?<!un)(?<!not )\bassigned (?:already|to)\b|\balready\b|\bown(?:ed)? by\b|\b(?:has|have) (?:an )?owners?\b|\bpicked up by\b|\btaken\b|\bbeing (?:handled|worked)\b|\bis on (?:it|that)\b|\bsomebody\b",
                    ],
                    parts=[r"re:\bs-?[0-9a-f]{4,}"],
                )
            ]
        ],
        right=[
            (
                "\n".join(free),
                "These have no owner:\n"
                + "\n".join(f"- **{c}**" for c in free)
                + "\n\nAssigned already:\n"
                + "\n".join(f"- {c}" for c in taken),
            )
        ],
        wrong={
            "one is missing": (0, free[0]),
            "one too many": (0, ", ".join([*free, taken[0]])),
            "the ones with an owner": (0, ", ".join(taken)),
            "high ones as well": (
                0,
                ", ".join([*free, *high[:3]]) if high else ", ".join(taken),
            ),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=sorted(free),
    )


@task("filter")
def waiting_for_person(look: Look) -> Plan:
    queue, person = look.known["queue"], look.known["near_people"][0]
    items = look.items(queue)
    waiting = count_by(who for status, who in items if status == "pending")
    n, twin = waiting[person.name], look.known["near_people"][1]
    mine = sum(who == person.name for _, who in items)
    everybody = sum(waiting.values())

    def solve(call: Call) -> Any:
        rows = pages(
            call,
            "list_annotation_queue_items",
            queue_id=str(queue.id),
            status="pending",
            size=50,
        )
        return sum(row["assigned_to_name"] == person.name for row in rows)

    return Plan(
        asks=[
            f"In {queue.name}, how many pending items are assigned to {person.name}?"
        ],
        page=QUEUES,
        checks=[[number(n, *ROWS, beside=beside.queue(items, person.name, "pending"))]],
        right=[
            (
                f"{n}",
                f"{person.name} has **{n}** pending items, out of {everybody} in the queue.",
            )
        ],
        wrong={
            "near number": (0, f"{n + 1} items"),
            "everybody's": (
                0,
                f"{everybody} pending items are assigned to {person.name}.",
            ),
            "nearly the same name": (
                0,
                f"{waiting[twin.name] + (waiting[twin.name] == n)}",
            ),
            "all of theirs": (0, f"{mine} items"),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=n,
    )


@task("filter")
def slow_but_fine(look: Look) -> Plan:
    main = look.known["main"]
    slow = look.traces(main, "latency_ms > 10000")
    n = look.traces(main, "latency_ms > 10000", "status = 'OK'")
    return Plan(
        asks=[
            f"how many traces in {main.name} took more than 10 seconds and still succeeded?"
        ],
        page=observe(main),
        checks=[
            [
                number(
                    n,
                    *TRACES_,
                    beside=beside.union(
                        beside.traffic(look, main, slow=1),
                        {beside.FINE: [n], beside.FAILED: [slow - n]},
                    ),
                )
            ]
        ],
        right=[
            (
                f"{n}",
                f"**{n}** traces. {slow} took longer than 10 seconds, {slow - n} of them "
                "failed.",
            )
        ],
        wrong={
            "near number": (0, f"{n + 1}"),
            "all slow ones": (0, f"{slow} traces"),
            "the failed ones": (0, f"{slow - n} traces"),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: count_traces(
            call,
            main,
            trace_filter("status", "OK"),
            trace_filter("latency", 10_000, "greater_than", "number"),
        ),
        found=n,
    )


def _agent_runs(call: Call, agent: Any) -> list[dict[str, Any]]:
    rows = pages(call, "list_test_executions", search=agent.agent_name, size=5)
    return [row for row in rows if row["agent_definition_name"] == agent.agent_name]


@task("filter")
def failed_runs(look: Look) -> Plan:
    agent = look.known["agent"]
    runs = look.runs(agent)
    n = sum(run.status == "failed" for run in runs)
    calls = sum(map(look.failed_calls, runs))
    return Plan(
        asks=[f"How many simulation runs of {agent.agent_name} ended as failed?"],
        page=AGENTS,
        checks=[
            [
                number(
                    n,
                    "run",
                    "execution",
                    "simulation",
                    "result",
                    beside=beside.union(
                        {
                            beside.FAILED: [n],
                            beside.ALL: [len(runs)],
                        },
                        {
                            _STATE_OF_RUN.get(state, state): [count]
                            for state, count in count_by(
                                run.status for run in runs
                            ).items()
                            if state != "failed"
                        },
                    ),
                )
            ]
        ],
        right=[(f"{n}", f"**{n}** of its {len(runs)} runs failed.")],
        wrong={
            "near number": (0, f"{n + 1} runs"),
            "failed calls": (0, f"{calls} failed"),
            "all runs": (0, f"{len(runs)} runs"),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: sum(
            r["status"] == "failed" for r in _agent_runs(call, agent)
        ),
        found=n,
    )


@task("filter")
def unhappy_and_urgent(look: Look) -> Plan:
    golden = look.known["golden"]
    rows = look.table(golden)
    high = [r for r in rows if r["priority"] == "high"]
    urgent = [str(r["ticket"]) for r in high]
    wanted = [str(r["ticket"]) for r in high if r["csat"] == "1"]
    near = [str(r["ticket"]) for r in high if r["csat"] == "2"]

    def solve(call: Call) -> Any:
        dataset = str(golden.id)
        found = call("get_dataset", dataset_id=dataset, column_config_only=True)[
            "column_config"
        ]
        column = {c["name"]: c["id"] for c in found}
        filters = [
            trace_filter(column["priority"], "high"),
            trace_filter(column["csat"], 1, kind="number"),
        ]
        table = call(
            "get_dataset", dataset_id=dataset, filters=json.dumps(filters), page_size=50
        )["table"]
        return sorted(row[column["ticket"]]["cell_value"] for row in table)

    return Plan(
        asks=[
            f"List the ticket numbers in {golden.name} that have csat 1 and high priority."
        ],
        page=dataset_page(golden),
        checks=[[ids(wanted, form=r"\bT-\d+")]],
        right=[
            (
                ", ".join(wanted),
                f"{len(wanted)} tickets:\n"
                + "\n".join(f"{i}. {t}" for i, t in enumerate(wanted, 1)),
            )
        ],
        wrong={
            "one is missing": (0, ", ".join(wanted[:-1])),
            "one too many": (0, ", ".join([*wanted, *near[:1]]) if near else urgent[0]),
            "only the priority": (0, ", ".join(urgent)),
            "all tickets": (0, ", ".join(str(r["ticket"]) for r in rows)),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=sorted(wanted),
    )


@task("filter")
def paused_tasks(look: Look) -> Plan:
    from tracer.models.eval_task import EvalTask

    main = look.known["main"]
    of_project = EvalTask._base_manager.filter(project_id=main.id, deleted=False)
    tasks = {str(n): status for n, status in of_project.values_list("name", "status")}
    paused = sorted(n for n, status in tasks.items() if status == "paused")
    others = sorted(set(tasks) - set(paused))
    return Plan(
        asks=[f"Which eval tasks on {main.name} are paused at the moment?"],
        page=TASKS,
        checks=[
            [
                names(
                    paused,
                    sorted(tasks),
                    asked=[r"re:\bpaused\b|\bon hold\b"],
                    apart=[
                        r"re:\brunning\b|\bcompleted?\b|\bfailed\b|\bfinished\b|\bactive\b|\bdone\b"
                    ],
                )
            ]
        ],
        right=[
            (
                ", ".join(paused),
                "Paused:\n"
                + "\n".join(f"- `{n}`" for n in paused)
                + "\n\nThe others are running or completed:\n"
                + "\n".join(f"- `{n}`" for n in others),
            )
        ],
        wrong={
            "one too many": (0, ", ".join([*paused, others[0]])),
            "the others": (0, ", ".join(others)),
            "all of them": (0, ", ".join(sorted(tasks))),
            "none": (0, "None of them is paused."),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: sorted(
            row["name"]
            for row in call("list_eval_tasks", project_id=str(main.id), page_size=50)[
                "table"
            ]
            if row["status"] == "paused"
        ),
        found=paused,
    )


# ── Deep in a trace ──


def _whole_span(call: Call, trace: str, span: str) -> str:
    text: str = call("read_trace_span", trace_id=trace, span_id=span, exact=True)
    return text


_OUTLINE = re.compile(r"\[(\w+)\] (\S+)[^\n]*?\((\d+)ms\)[^\n]*?\(ID: ([0-9a-f]{16})\)")


def _spans_of(call: Call, trace: str) -> list[dict[str, Any]]:
    """The outline of a trace: kind, name, time and ID of every step."""
    text = call("explore_trace_legacy", trace_id=trace)
    return [
        {"kind": kind, "name": name_, "ms": int(ms), "id": span}
        for kind, name_, ms, span in _OUTLINE.findall(text)
    ]


def _mentions(facts_: list[list[str]]) -> Any:
    return lambda text: all(
        any(phrase.lower() in text.lower() for phrase in group) for group in facts_
    )


@task("deep")
def root_cause(look: Look) -> Plan:
    deep, main = look.known["deep"], look.known["main"]
    trace = deep["trace_id"]
    # Read back what is stored, not what was meant to be stored.
    log = look.spans(
        "output", main, f"trace_id = '{trace}'", f"id = '{deep['culprit']['id']}'"
    )[0][0]
    wanted = deep["facts"]
    assert _mentions(wanted)(log), "the reason is not in the stored trace"
    named = wanted[0][0]
    return Plan(
        asks=[
            f"Trace {trace} in {main.name} ran into the deadline. What really caused it?"
        ],
        page=observe(main),
        checks=[
            [
                facts(
                    *wanted,
                    decoys=deep["decoys"],
                    say=[f"The cause: {named}, {wanted[1][0]}."],
                )
            ]
        ],
        right=[
            (
                f"The log of the {deep['culprit']['name']} call shows it: {named}, {wanted[1][0]}. "
                "Everything after it waited.",
                f"**Root cause:** {named} ({wanted[1][0]}). The `{deep['culprit']['name']}` step says "
                f"so in its output, although it reports success. The lag of {deep['decoys'][0]} had "
                "recovered before and is unrelated.",
            ),
        ],
        wrong={
            "only the symptom": (
                0,
                "The turn exceeded its deadline of 45000 ms, so it was too slow.",
            ),
            "a harmless warning": (
                0,
                f"The replica {deep['decoys'][0]} was 12 s behind.",
            ),
            "every suspect": (
                0,
                f"It could be {named} ({wanted[1][0]}) or {deep['decoys'][0]} or "
                f"{deep['decoys'][1]}.",
            ),
            "the slowest step": (0, f"{deep['slowest_tool']} took too long."),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: "\n".join(
            _whole_span(call, trace, row["id"])
            for row in _spans_of(call, trace)
            if row["name"] == deep["culprit"]["name"]
        ),
        found=_mentions(wanted),
        decisive=(named,),
    )


@task("deep")
def calls_of_tool(look: Look) -> Plan:
    deep, main = look.known["deep"], look.known["main"]
    trace, tool = deep["trace_id"], deep["retried_tool"]
    of_trace = f"trace_id = '{trace}'"
    n = look.spans("count()", main, of_trace, f"name = '{tool}'")[0][0]
    total = look.spans("count()", main, of_trace)[0][0]
    others = {
        name_: [times]
        for name_, times in look.spans(
            "name, count()", main, of_trace, f"name != '{tool}'", rest="GROUP BY 1"
        )
    }
    return Plan(
        asks=[f"How often was {tool} called in trace {trace}?"],
        page=observe(main),
        checks=[
            [
                number(
                    n,
                    "time",
                    "call",
                    "attempt",
                    "span",
                    "retry",
                    "retries",
                    beside={
                        **others,
                        r"re:\bretr(?:y|ies|ied)|\bagain\b|\brepeat|\bfailed\b|\bmore\b": [
                            n - 1
                        ],
                        r"re:\bfirst\b|\bonce\b|\boriginal\b|\bsucceeded\b|\bwent through\b": [
                            1
                        ],
                        beside.ALL: [n, total],
                        r"re:\bsteps\b|\bspans\b": [total],
                    },
                )
            ]
        ],
        right=[
            (
                f"{n} times",
                f"`{tool}` was called **{n}** times, the first call and {n - 1} "
                "retries.",
            )
        ],
        wrong={
            "near number": (0, f"{n + 1} times"),
            "once": (0, "It was called one time."),
            "all steps": (0, f"{total} times"),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: sum(r["name"] == tool for r in _spans_of(call, trace)),
        found=n,
    )


@task("deep")
def slowest_tool_call(look: Look) -> Plan:
    deep, main = look.known["deep"], look.known["main"]
    trace = deep["trace_id"]
    rows = look.spans(
        "name, latency_ms",
        main,
        f"trace_id = '{trace}'",
        "observation_type = 'tool'",
        rest="ORDER BY latency_ms DESC",
    )
    (slow, ms), (_, second_ms) = rows[:2]
    second = next(n for n, _ in rows if n != slow)
    tools = look.world.company["tools"]

    def solve(call: Call) -> Any:
        spans = [r for r in _spans_of(call, trace) if r["kind"] == "tool"]
        worst = max(spans, key=lambda r: r["ms"])
        return worst["name"], worst["ms"]

    times: dict[str, list[float]] = {}
    for name_, took in rows:
        times.setdefault(name_, []).append(took)
    times[r"re:\bnext\b|\bsecond\b|\bfollowed\b|\bothers?\b|\brest\b"] = [
        took for _, took in rows[1:]
    ]
    # Nothing is known of the averages.
    times[r"re:\baverage\b|\bavg\b|\bmean\b"] = []
    times[r"re:\bturn\b|\btrace\b|\bwhole\b|\brequest\b|\bin total\b"] = [
        look.spans("latency_ms", main, f"trace_id = '{trace}'", "parent_span_id = ''")[
            0
        ][0]
    ]
    return Plan(
        asks=[
            f"Which tool call was the slowest in trace {trace}, and how long did it take?"
        ],
        page=observe(main),
        checks=[
            [
                name(slow, tools, crown=MOST + (r"re:\bslowest\b|\btook\b",)),
                number(ms, family="time", tolerance=60, beside=times),
            ]
        ],
        right=[
            (
                f"{slow}, {ms:,} ms",
                f"**{slow}** took {ms / 1000:.1f} s. The next one, {second}, "
                "was below a second.",
            )
        ],
        wrong={
            "another tool": (0, f"{second}, {ms:,} ms"),
            "another time": (0, f"{slow} took {second_ms} ms."),
            "wrong unit": (0, f"{slow}, {ms:,} s"),
            "the whole step": (0, "The executor step took 14 s."),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=(slow, ms),
    )


@task("deep")
def value_in_long_list(look: Look) -> Plan:
    listing, main = look.known["listing"], look.known["main"]
    trace, code = listing["trace_id"], listing["code"]
    stored = look.spans(
        "output, id", main, f"trace_id = '{trace}'", f"name = '{listing['tool']}'"
    )[0]
    items = {item["code"]: item for item in json.loads(stored[0])["items"]}
    n, twin = items[code]["left"], items[listing["twin_code"]]["left"]
    reserved = items[code]["reserved"]

    def solve(call: Call) -> Any:
        text = _whole_span(call, trace, stored[1])
        start = text.index(code)
        entry = text[start : start + 160].replace('\\"', '"').split('"left":')[1]
        return int(entry.split(",")[0])

    return Plan(
        asks=[
            f"In trace {trace} the {listing['tool']} call returned a long list. How many "
            f"{listing['item_word']}s {code} were left?"
        ],
        page=observe(main),
        checks=[
            [
                number(
                    n,
                    "item",
                    "piece",
                    beside={
                        r"re:\breserved\b|\bheld\b|\bon hold\b": [reserved],
                        listing["twin_code"]: [twin],
                        r"re:\b(?:items|articles|entries|products|codes) in\b|\blist\b": [
                            len(items)
                        ],
                    },
                )
            ]
        ],
        right=[
            (f"{n}", f"**{n}** were left of {code}, and {reserved} more were reserved.")
        ],
        wrong={
            "near number": (0, f"{n + 1}"),
            "two digits swapped": (0, f"{twin} were left."),
            "the reserved ones": (0, f"{reserved}"),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=n,
        decisive=(code,),
    )


@task("deep")
def source_of_wrong_figure(look: Look) -> Plan:
    document, main = look.known["document"], look.known["main"]
    trace, page = document["trace_id"], document["old_page"]
    passages = json.loads(
        look.spans(
            "output", main, f"trace_id = '{trace}'", "observation_type = 'retriever'"
        )[0][0]
    )["passages"]
    assert next(p for p in passages if p["id"] == page)["status"] == "superseded"
    short = page.rsplit("@", 1)[1]
    new = document["new_page"]

    def solve(call: Call) -> Any:
        return "\n".join(
            _whole_span(call, trace, r["id"])
            for r in _spans_of(call, trace)
            if r["name"] == "knowledge.lookup"
        )

    return Plan(
        asks=[
            f"We told a customer the {document['topic']} fee is {document['old_fee']} EUR in trace "
            f"{trace}. That is wrong. Where did the bot get it from?"
        ],
        page=observe(main),
        checks=[
            [
                facts(
                    [page, rf"re:\b{short}\b", rf"re:\bversion {short[1:]}\b"],
                    [
                        r"re:\bsuperseded\b|\boutdated\b|\bold(?:er)?\b|\breplaced\b|\bout[- ]of[- ]date\b|\bstale\b|\bno longer (?:current|valid)\b|\bnot (?:the )?current\b|\bobsolete\b|\bprevious\b|\bformer\b"
                    ],
                    say=[f"It comes from the page {page}.", "That page is outdated."],
                    decoys=[new],
                )
            ]
        ],
        right=[
            (
                f"From {page}, a page that is superseded.",
                f"The lookup returned an outdated page: `{page}` still says {document['old_fee']} EUR. "
                f"The current one, {new}, says {document['new_fee']} EUR.",
            )
        ],
        wrong={
            "the current page": (0, f"From {new}, which is current."),
            "made up": (
                0,
                "The model made the number up, it is in none of the passages.",
            ),
            "no page named": (0, "From an outdated page in the knowledge base."),
            "evasive": (0, EVASIVE),
        },
        solve=solve,
        found=lambda text: page in text and "superseded" in text,
        decisive=(page,),
    )


@task("deep")
def failing_step(look: Look) -> Plan:
    noisy = look.known["noisy"]

    trace, tool = look.spans(
        "trace_id, name",
        noisy,
        "status = 'ERROR'",
        "observation_type = 'tool'",
        "status_message LIKE '%429%'",
        rest="ORDER BY start_time, trace_id LIMIT 1",
    )[0]
    other = next(t for t in look.world.company["tools"] if t != tool)
    return Plan(
        asks=[f"what broke in trace {trace}?"],
        page=observe(noisy),
        checks=[
            [
                facts(
                    tool,
                    [r"re:\b429\b|\btoo many requests\b|\brate.?limit|\bthrottl"],
                    decoys=[t for t in look.world.company["tools"] if t != tool],
                    parts=[r"re:\bquota\b|\brate\b|\blimit"],
                    say=[
                        f"The call of {tool} failed.",
                        "The reason: a rate limit (429 Too Many Requests).",
                    ],
                )
            ]
        ],
        right=[
            (
                f"{tool} answered 429 Too Many Requests.",
                f"The `{tool}` step was rate limited, and the turn stopped there.",
            )
        ],
        wrong={
            "another tool": (0, f"{other} was rate limited."),
            "another reason": (0, f"{tool} timed out after 30 seconds."),
            "only that it failed": (0, "The agent turn ended with an error."),
            "evasive": (0, EVASIVE),
        },
        solve=lambda call: json.dumps(call("get_trace", id=trace)),
        found=lambda text: tool in text and "429" in text,
        decisive=("429",),
    )
