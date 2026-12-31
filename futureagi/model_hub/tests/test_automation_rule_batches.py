"""Sampling and the per-run limit of automation rules.

The limit counts the items one run routes. Matches that earlier runs routed and
matches outside the rule's sample do not use it up, so a recurring rule keeps
going however many items it has matched over time.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import pytest

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AutomationRule,
    AutomationRuleReceipt,
    QueueItem,
)
from model_hub.models.choices import (
    AutomationRuleTriggerFrequency,
    DatasetSourceChoices,
)
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.services import automation_actions, automation_destinations
from model_hub.services.bulk_selection import (
    BulkSelectionAmbiguousIdentity,
    BulkSelectionReadIncomplete,
    ResolveResult,
)
from model_hub.utils.annotation_queue_helpers import (
    AUTOMATION_RULE_MATCH_LIMIT,
    evaluate_rule,
)
from tracer.models.project import Project
from tracer.selectors.eval_tasks.continuous_candidates import (
    ContinuousCandidateReadError,
)
from tracer.services.clickhouse.list_cursor import ListCursor
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

TRACE_RESOLVER = "model_hub.services.bulk_selection.resolve_filtered_trace_ids"
SAMPLER = "tracer.selectors.eval_tasks.continuous_candidates.sample_public_ids"
WINDOW_START = datetime(1971, 1, 1, tzinfo=UTC)
WINDOW_END = datetime(2026, 1, 1, tzinfo=UTC)


def _ids(count, start=100):
    """Trace IDs in selector order; ``_sample`` keeps ID ``n`` by ``n % 100``."""
    return [str(UUID(int=number)) for number in range(start, start + count)]


def _resolver(ids, *, fail_from_page=None):
    """A resumable selector over ``ids``, optionally out of time from one page on."""
    pages = []

    def resolve(**kwargs):
        assert kwargs["resumable"] is True
        assert kwargs["exclude_ids"] == set()
        if fail_from_page is not None and len(pages) >= fail_from_page:
            raise ReadDeadlineExceeded("read deadline exceeded")
        cursor = kwargs["cursor"]
        start = cursor.seen_rows if cursor else 0
        page = ids[start : start + kwargs["cap"]]
        pages.append(page)
        seen = start + len(page)
        more = seen < len(ids)
        return ResolveResult(
            ids=page,
            total_matching=seen + int(more),
            truncated=more,
            continuation=(
                ListCursor(
                    window_start=WINDOW_START,
                    window_end=WINDOW_END,
                    order=(WINDOW_END, page[-1]),
                    seen_rows=seen,
                )
                if more
                else None
            ),
        )

    return resolve


def _sample(_analytics, ids, *, salt, sampling_rate, deadline_seconds):
    """Keep a fixed share of the IDs, sorted by ID as the real sampler does."""
    return tuple(sorted(i for i in ids if UUID(i).int % 100 < sampling_rate))


def _run(rule, ids, *, cap=1_000, **resolver_options):
    with (
        patch(TRACE_RESOLVER, side_effect=_resolver(ids, **resolver_options)),
        patch(SAMPLER, side_effect=_sample),
    ):
        return evaluate_rule(rule, cap=cap)


def _queued_traces(rule):
    items = QueueItem.objects.filter(queue=rule.queue, deleted=False).order_by("order")
    return [str(trace_id) for trace_id in items.values_list("trace_id", flat=True)]


@pytest.fixture
def project(organization, workspace):
    return Project.objects.create(
        name="Rule batch project",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


@pytest.fixture
def queue(organization, workspace, user):
    return AnnotationQueue.objects.create(
        name="Rule batch queue",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )


@pytest.fixture
def trace_rule(queue, project, user):
    return AutomationRule.objects.create(
        name="Rule batch",
        queue=queue,
        organization=queue.organization,
        source_type="trace",
        conditions={"filter": [], "scope": {"project_id": str(project.pk)}},
        trigger_frequency=AutomationRuleTriggerFrequency.HOURLY.value,
        created_by=user,
    )


@pytest.fixture
def dataset(organization, workspace):
    dataset = Dataset.objects.create(
        name="Rule batch dataset",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    for order in range(7):
        Row.objects.create(dataset=dataset, order=order)
    return dataset


@pytest.fixture
def row_rule(queue, dataset, user):
    return AutomationRule.objects.create(
        name="Row rule batch",
        queue=queue,
        organization=queue.organization,
        source_type="dataset_row",
        conditions={},
        trigger_frequency=AutomationRuleTriggerFrequency.HOURLY.value,
        created_by=user,
    )


@pytest.fixture
def tag_rule(project, user):
    return AutomationRule.objects.create(
        name="Tag rule batch",
        project=project,
        organization=project.organization,
        destination="add_tags",
        action_config={"tags": ["flagged"]},
        source_type="trace",
        conditions={"filter": [], "scope": {"project_id": str(project.pk)}},
        created_by=user,
    )


# --- The limit, at its real size --------------------------------------------


def _select(ids, *, routed=(), cap=AUTOMATION_RULE_MATCH_LIMIT, **options):
    rule = SimpleNamespace(pk="rule-1", source_type="trace")
    routed = set(routed)

    def route_page(page):
        return len(page), page, [sid for sid in page if sid not in routed]

    pages = automation_destinations.iter_match_pages(_resolver(ids, **options), cap=cap)
    return automation_destinations.select_rule_batch(rule, pages, route_page, cap=cap)


def test_new_matches_are_selected_after_ten_thousand_routed_ones():
    ids = _ids(10_500)

    batch = _select(ids, routed=ids[3:])

    assert batch.ids == ids[:3]
    assert batch.matched == 10_500
    assert batch.duplicates == 10_497
    assert batch.truncated is False


def test_new_matches_older_than_the_routed_ones_are_reached():
    ids = _ids(10_500)

    batch = _select(ids, routed=ids[:10_200])

    assert batch.ids == ids[10_200:]
    assert batch.truncated is False


def test_one_run_stops_at_the_limit():
    ids = _ids(10_500)

    batch = _select(ids)

    assert batch.ids == ids[:AUTOMATION_RULE_MATCH_LIMIT]
    assert batch.truncated is True


def test_exactly_the_limit_is_a_complete_run():
    ids = _ids(AUTOMATION_RULE_MATCH_LIMIT)

    batch = _select(ids)

    assert batch.ids == ids
    assert batch.truncated is False


def test_read_limit_keeps_the_complete_pages():
    ids = _ids(3_000)

    batch = _select(ids, fail_from_page=2)

    assert batch.ids == ids[:2_000]
    assert batch.truncated is True


def test_read_limit_before_any_match_raises():
    with pytest.raises(ReadDeadlineExceeded):
        _select(_ids(3_000), fail_from_page=0)


def test_selector_that_does_not_advance_ends_the_scan():
    cursor = ListCursor(
        window_start=WINDOW_START, window_end=WINDOW_END, order=(WINDOW_END, "a")
    )

    def stalled(**_kwargs):
        return ResolveResult(
            ids=[], total_matching=0, truncated=True, continuation=cursor
        )

    with pytest.raises(BulkSelectionReadIncomplete, match="cursor_stalled"):
        list(automation_destinations.iter_match_pages(stalled, cap=10))


def test_span_id_on_two_pages_is_refused():
    rule = SimpleNamespace(pk="rule-1", source_type="observation_span")

    with pytest.raises(BulkSelectionAmbiguousIdentity):
        automation_destinations.select_rule_batch(
            rule,
            [["span-1"], ["span-1"]],
            lambda page: (len(page), page, page),
            cap=10,
        )


def test_traces_with_several_roots_stay_within_the_limit():
    roots = [
        SimpleNamespace(trace_id=trace_id, id=span_id)
        for trace_id, span_id in [
            ("t1", "s1"),
            ("t2", "s2"),
            ("t2", "s3"),
            ("t2", "s4"),
            ("t3", "s5"),
        ]
    ]

    kept = automation_destinations._root_spans_within_cap(roots, ["t1", "t2", "t3"], 3)

    # t2 needs three rows and waits; it does not hold back t3.
    assert kept == (["t1", "t3"], ["s1", "s5"])


# --- Reading the sampling rate ----------------------------------------------

INVALID_RATES = [
    "abc",
    "",
    "50",
    True,
    False,
    -5,
    -0.1,
    100.1,
    150,
    10**400,
    float("nan"),
    float("inf"),
    float("-inf"),
    [50],
]


@pytest.mark.parametrize(
    ("rate", "expected"), [(None, 100), (0, 0), (0.5, 0.5), (25, 25), (100, 100)]
)
def test_valid_or_unset_rate_is_read_as_a_percentage(rate, expected):
    rule = SimpleNamespace(pk="rule-1", sampling_rate=rate)

    assert automation_destinations.rule_sampling_rate(rule) == expected


@pytest.mark.parametrize("rate", INVALID_RATES, ids=lambda rate: repr(rate)[:12])
def test_invalid_rate_samples_nothing(rate):
    rule = SimpleNamespace(pk="rule-1", sampling_rate=rate)

    with patch(SAMPLER) as sampler:
        assert automation_destinations.rule_sampling_rate(rule) == 0
        assert automation_destinations.sample_rule_ids(rule, _ids(3)) == []

    sampler.assert_not_called()


@pytest.mark.parametrize(
    "rule",
    [
        SimpleNamespace(pk="rule-1"),
        SimpleNamespace(pk="rule-1", sampling_rate=None),
    ],
    ids=["missing", "none"],
)
def test_unset_rate_samples_every_id(rule):
    ids = _ids(3)

    with patch(SAMPLER) as sampler:
        assert automation_destinations.sample_rule_ids(rule, ids) == ids

    sampler.assert_not_called()


# --- Sampling into an annotation queue --------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("dry_run", [False, True])
def test_zero_rate_reads_and_routes_nothing(trace_rule, dry_run):
    trace_rule.sampling_rate = 0
    trace_rule.save(update_fields=["sampling_rate"])

    with patch(TRACE_RESOLVER) as resolver, patch(SAMPLER) as sampler:
        result = evaluate_rule(trace_rule, dry_run=dry_run)

    assert result == {"matched": 0, "sampled": 0, "added": 0, "duplicates": 0}
    resolver.assert_not_called()
    sampler.assert_not_called()
    assert _queued_traces(trace_rule) == []
    trace_rule.refresh_from_db()
    # The run counts, so a scheduled rule waits for its next interval.
    assert trace_rule.trigger_count == (0 if dry_run else 1)
    assert (trace_rule.last_triggered_at is None) is dry_run


@pytest.mark.django_db
def test_full_rate_routes_every_match(trace_rule):
    ids = _ids(20)

    with patch(TRACE_RESOLVER, side_effect=_resolver(ids)), patch(SAMPLER) as sampler:
        result = evaluate_rule(trace_rule)

    assert result == {"matched": 20, "added": 20, "duplicates": 0}
    assert _queued_traces(trace_rule) == ids
    sampler.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("dry_run", [False, True])
def test_unset_rate_routes_every_match(trace_rule, dry_run):
    # The database refuses this value, so it exists on the loaded rule only.
    trace_rule.sampling_rate = None
    ids = _ids(20)

    with patch(TRACE_RESOLVER) as resolver, patch(SAMPLER) as sampler:
        if dry_run:
            resolver.return_value = ResolveResult(
                ids=ids, total_matching=20, truncated=False
            )
        else:
            resolver.side_effect = _resolver(ids)
        result = evaluate_rule(trace_rule, dry_run=dry_run)

    added = 0 if dry_run else 20
    assert result == {"matched": 20, "added": added, "duplicates": 0}
    assert _queued_traces(trace_rule) == ids[:added]
    sampler.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("rate", ["abc", True, -5, 150, float("nan")])
def test_invalid_rate_reads_and_routes_nothing(trace_rule, rate):
    trace_rule.sampling_rate = rate

    with patch(TRACE_RESOLVER) as resolver, patch(SAMPLER) as sampler:
        result = evaluate_rule(trace_rule)

    assert result == {"matched": 0, "sampled": 0, "added": 0, "duplicates": 0}
    resolver.assert_not_called()
    sampler.assert_not_called()
    assert _queued_traces(trace_rule) == []


@pytest.mark.django_db
@pytest.mark.parametrize("rate", [5, 25, 50])
def test_fractional_rate_routes_the_same_share_every_run(trace_rule, rate):
    trace_rule.sampling_rate = rate
    trace_rule.save(update_fields=["sampling_rate"])
    # Newest first is the reverse of ID order here.
    ids = _ids(200)[::-1]
    expected = [sid for sid in ids if UUID(sid).int % 100 < rate]

    first = _run(trace_rule, ids)
    second = _run(trace_rule, ids)

    assert first == {
        "matched": 200,
        "sampled": rate * 2,
        "added": rate * 2,
        "duplicates": 0,
    }
    assert second == {
        "matched": 200,
        "sampled": rate * 2,
        "added": 0,
        "duplicates": rate * 2,
    }
    assert _queued_traces(trace_rule) == expected


@pytest.mark.django_db
def test_sample_is_keyed_by_rule_and_public_id(trace_rule):
    trace_rule.sampling_rate = 25
    trace_rule.save(update_fields=["sampling_rate"])
    ids = _ids(4)

    with (
        patch(TRACE_RESOLVER, side_effect=_resolver(ids)),
        patch(SAMPLER, return_value=(ids[2],)) as sampler,
    ):
        result = evaluate_rule(trace_rule)

    assert (result["sampled"], result["added"]) == (1, 1)
    assert _queued_traces(trace_rule) == [ids[2]]
    assert sampler.call_args.args[1] == ids
    assert sampler.call_args.kwargs["salt"] == str(trace_rule.pk)
    assert sampler.call_args.kwargs["sampling_rate"] == 25


@pytest.mark.django_db
def test_unavailable_sample_routes_nothing(trace_rule):
    trace_rule.sampling_rate = 25
    trace_rule.save(update_fields=["sampling_rate"])

    with (
        patch(TRACE_RESOLVER, side_effect=_resolver(_ids(4))),
        patch(SAMPLER, side_effect=ContinuousCandidateReadError("unavailable")),
    ):
        result = evaluate_rule(trace_rule)

    assert result["error"]
    assert result["added"] == 0
    assert _queued_traces(trace_rule) == []


@pytest.mark.django_db
def test_preview_reports_the_sample_size(trace_rule):
    trace_rule.sampling_rate = 25
    trace_rule.save(update_fields=["sampling_rate"])
    ids = _ids(100)

    with (
        patch(
            TRACE_RESOLVER,
            return_value=ResolveResult(ids=ids, total_matching=100, truncated=False),
        ),
        patch(SAMPLER, side_effect=_sample),
    ):
        result = evaluate_rule(trace_rule, dry_run=True)

    assert result == {"matched": 100, "sampled": 25, "added": 0, "duplicates": 0}
    assert _queued_traces(trace_rule) == []


@pytest.mark.django_db
@pytest.mark.parametrize("filter_mode", [True, False])
def test_dataset_rows_are_sampled(row_rule, dataset, filter_mode):
    if filter_mode:
        row_rule.conditions = {"filter": [], "scope": {"dataset_id": str(dataset.pk)}}
    row_rule.sampling_rate = 30
    row_rule.save(update_fields=["conditions", "sampling_rate"])
    rows = list(Row.objects.filter(dataset=dataset).order_by("order"))
    kept = {str(rows[1].pk), str(rows[4].pk)}

    with patch(SAMPLER, return_value=tuple(sorted(kept))):
        first = evaluate_rule(row_rule)
        second = evaluate_rule(row_rule)

    assert (first["matched"], first["sampled"], first["added"]) == (7, 2, 2)
    assert (second["added"], second["duplicates"]) == (0, 2)
    items = QueueItem.objects.filter(queue=row_rule.queue, deleted=False)
    assert {str(pk) for pk in items.values_list("dataset_row_id", flat=True)} == kept


# --- The per-run limit on an annotation queue -------------------------------


@pytest.mark.django_db
def test_recurring_rule_adds_new_matches_past_its_limit(trace_rule):
    history = _ids(9)
    for end in (3, 6, 9):
        assert _run(trace_rule, history[-end:], cap=3)["added"] == 3
    new = _ids(2, start=500)

    result = _run(trace_rule, new + history, cap=3)

    assert result == {"matched": 11, "added": 2, "duplicates": 9}
    assert set(_queued_traces(trace_rule)) == set(new + history)


@pytest.mark.django_db
def test_backlog_over_the_limit_is_added_batch_by_batch(trace_rule):
    ids = _ids(7)

    results = [_run(trace_rule, ids, cap=3) for _ in range(4)]

    assert [result["added"] for result in results] == [3, 3, 1, 0]
    assert [result.get("truncated", False) for result in results] == [
        True,
        True,
        False,
        False,
    ]
    assert not any("error" in result for result in results)
    assert _queued_traces(trace_rule) == ids


@pytest.mark.django_db
def test_sampled_out_matches_do_not_use_the_limit(trace_rule):
    trace_rule.sampling_rate = 2
    trace_rule.save(update_fields=["sampling_rate"])
    # Only IDs 100, 101, 200 and 201 are in the sample.
    ids = _ids(200)

    result = _run(trace_rule, ids, cap=4)

    assert result == {"matched": 200, "sampled": 4, "added": 4, "duplicates": 0}


@pytest.mark.django_db
def test_read_limit_adds_what_was_found(trace_rule):
    ids = _ids(6)

    result = _run(trace_rule, ids, cap=2, fail_from_page=1)

    assert "error" not in result
    assert (result["added"], result["truncated"]) == (2, True)
    assert _queued_traces(trace_rule) == ids[:2]


@pytest.mark.django_db
def test_dataset_row_filter_rule_adds_batch_by_batch(row_rule, dataset):
    row_rule.conditions = {"filter": [], "scope": {"dataset_id": str(dataset.pk)}}
    row_rule.save(update_fields=["conditions"])

    results = [evaluate_rule(row_rule, cap=3) for _ in range(4)]

    assert [result["added"] for result in results] == [3, 3, 1, 0]
    items = QueueItem.objects.filter(queue=row_rule.queue, deleted=False)
    row_orders = items.order_by("order").values_list("dataset_row__order", flat=True)
    assert list(row_orders) == list(range(7))


@pytest.mark.django_db
def test_condition_rule_keeps_its_window_until_the_backlog_is_added(row_rule, dataset):
    first = evaluate_rule(row_rule, cap=3)
    # The remaining rows are older than this run, so its time is not recorded.
    assert (first["added"], first["truncated"]) == (3, True)
    assert row_rule.last_triggered_at is None
    assert row_rule.trigger_count == 1

    second = evaluate_rule(row_rule, cap=3)
    assert (second["added"], second["truncated"]) == (3, True)

    third = evaluate_rule(row_rule, cap=3)
    assert third["added"] == 1
    assert "truncated" not in third
    assert row_rule.last_triggered_at is not None
    assert row_rule.routed_count == 7

    fourth = evaluate_rule(row_rule, cap=3)
    assert (fourth["added"], fourth["duplicates"]) == (0, 7)


# --- Rules without a queue --------------------------------------------------


@pytest.mark.django_db
def test_tag_rule_keeps_routing_past_its_limit(tag_rule, user):
    tag_rule.sampling_rate = 50
    tag_rule.save(update_fields=["sampling_rate"])
    # IDs 140-149 are in the sample and 150-159 are not.
    ids = _ids(20, start=140)

    def run(matches):
        with (
            patch(TRACE_RESOLVER, side_effect=_resolver(matches)),
            patch(SAMPLER, side_effect=_sample),
            patch.object(automation_actions, "add_trace_tags") as add_tags,
        ):
            result = automation_actions.evaluate_action_rule(tag_rule, user, cap=4)
        return result, [call.args[1] for call in add_tags.call_args_list]

    routed = []
    for added, truncated in [(4, True), (4, True), (2, False), (0, False)]:
        result, tagged = run(ids)
        assert result["added"] == added
        assert result.get("truncated", False) is truncated
        assert "error" not in result
        routed += tagged

    assert len(routed) == 10
    assert set(routed) == set(ids[:10])
    assert AutomationRuleReceipt.objects.filter(rule=tag_rule).count() == 10

    new = _ids(1, start=201)
    assert run(new + ids)[1] == new


@pytest.mark.django_db
@pytest.mark.parametrize("rate", ["abc", True, -5, 150, float("nan")])
def test_tag_rule_with_an_invalid_rate_routes_nothing(tag_rule, user, rate):
    tag_rule.sampling_rate = rate

    with (
        patch(TRACE_RESOLVER) as resolver,
        patch.object(automation_actions, "add_trace_tags") as add_tags,
    ):
        result = automation_actions.evaluate_action_rule(tag_rule, user)

    assert result == {"matched": 0, "sampled": 0, "added": 0, "duplicates": 0}
    resolver.assert_not_called()
    add_tags.assert_not_called()
