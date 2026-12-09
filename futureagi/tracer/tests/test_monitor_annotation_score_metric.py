"""Alerts on human and end-user feedback scores (metric type ``annotation_score``).

A feedback-score monitor watches one annotation label of its own project: the
share of thumbs-up for a thumbs label, the average for a numeric or star label,
the share holding a chosen option for a categorical label. Its value is read
from ``model_hub_score``:

- only the monitor's project (``tracer_project_id``); a NULL project never counts;
- only live rows (application and CDC delete flags) of that label;
- the window is the score's own ``created_at``, half-open;
- an edited score counts once, with its current value (FINAL over the
  ReplacingMergeTree version).

The ClickHouse cases need the test ClickHouse sidecar (the same owned-database
harness as test_eval_quality_routing_exact_ch.py). On the rig they must run:
zero skipped is the pass condition. The serializer, options and builder cases
need only Postgres.
"""

import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from rest_framework.test import APIRequestFactory

from accounts.models.organization import Organization
from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from tracer.models.project import Project
from tracer.services.clickhouse.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
)
from tracer.services.clickhouse.schema import (
    CDC_MODEL_HUB_SCORE,
    _to_single_node_engine,
)
from tracer.services.clickhouse.v2.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilderV2,
)

SCORE_METRIC = "annotation_score"
START = datetime.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(
    hours=1
)
END = START + timedelta(hours=1)
INSIDE = START + timedelta(minutes=10)
PROJECT = UUID(int=480101)
OTHER_PROJECT = UUID(int=480102)
ORGANIZATION = UUID(int=480103)
LABEL = UUID(int=480104)

BUILDERS = pytest.mark.parametrize(
    "builder_class",
    [MonitorMetricsQueryBuilder, MonitorMetricsQueryBuilderV2],
    ids=["v1", "v2"],
)

UP = {"value": "up"}
DOWN = {"value": "down"}


# ---------------------------------------------------------------------------
# ClickHouse harness
# ---------------------------------------------------------------------------


@contextmanager
def _store():
    with _ch_test_owned_database("test_monitor_score_metric_") as database:
        _ch_test_apply_v2_schema(database)
        with _ch_test_native_client(database=database) as native:
            native.execute(_to_single_node_engine(CDC_MODEL_HUB_SCORE))
            http = _open_ch_test_http_client(database=database)
            try:
                yield native
            finally:
                http.close()


@pytest.fixture
def store():
    with _store() as native:
        yield Scores(native)


class Scores:
    """Writes model_hub_score rows the way the CDC mirror lands them."""

    COLUMNS = (
        "id",
        "source_type",
        "trace_id",
        "observation_span_id",
        "tracer_project_id",
        "label_id",
        "value",
        "score_source",
        "organization_id",
        "deleted",
        "created_at",
        "updated_at",
        "_peerdb_synced_at",
        "_peerdb_is_deleted",
        "_peerdb_version",
    )

    def __init__(self, native):
        self.native = native

    def add(
        self,
        value,
        *,
        project=PROJECT,
        label=LABEL,
        source="human",
        created_at=INSIDE,
        updated_at=None,
        deleted=0,
        cdc_deleted=0,
        version=1,
        score_id=None,
    ):
        score_id = score_id or uuid4()
        row = {
            "id": score_id,
            "source_type": "observation_span",
            "trace_id": uuid4(),
            "observation_span_id": uuid4().hex[:16],
            "tracer_project_id": project,
            "label_id": label,
            "value": json.dumps(value),
            "score_source": source,
            "organization_id": ORGANIZATION,
            "deleted": deleted,
            "created_at": created_at,
            "updated_at": updated_at or created_at,
            "_peerdb_synced_at": created_at,
            "_peerdb_is_deleted": cdc_deleted,
            "_peerdb_version": version,
        }
        self.native.execute(
            f"INSERT INTO model_hub_score ({', '.join(self.COLUMNS)}) VALUES",
            [tuple(row[column] for column in self.COLUMNS)],
        )
        return score_id

    def run(self, query_and_params):
        query, params = query_and_params
        rows, columns = self.native.execute(query, params, with_column_types=True)
        names = [name for name, _type in columns]
        return [dict(zip(names, row, strict=True)) for row in rows]


def _builder(builder_class, *, output_type="bool", filters=None, choice=None):
    return builder_class(
        project_id=str(PROJECT),
        filters=filters or {},
        annotation_label_id=str(LABEL),
        annotation_output_type=output_type,
        threshold_metric_value=choice,
    )


def _value(store, builder):
    rows = store.run(builder.build_metric_value_query(SCORE_METRIC, START, END))
    assert len(rows) == 1, rows
    return rows[0]["value"]


# ---------------------------------------------------------------------------
# Value semantics (live ClickHouse)
# ---------------------------------------------------------------------------


@BUILDERS
def test_value_counts_only_this_projects_scores(store, builder_class):
    for value in (UP, UP, UP, DOWN):
        store.add(value)
    # The same label scored in another project: four downs would pull this
    # project's 75% to 37.5% if the read were not fenced to the project.
    for _ in range(4):
        store.add(DOWN, project=OTHER_PROJECT)

    builder = _builder(builder_class)
    assert _value(store, builder) == pytest.approx(75.0)

    # The baseline and the history read the same rows.
    stats = store.run(
        builder.build_historical_stats_query(SCORE_METRIC, START, END, periods=1.0)
    )
    assert stats[0]["mean"] == pytest.approx(75.0)
    series = store.run(builder.build_time_series_query(SCORE_METRIC, START, END, 3600))
    assert [row["value"] for row in series] == [pytest.approx(75.0)]


@BUILDERS
def test_null_tracer_project_id_rows_excluded(store, builder_class):
    store.add(UP)
    for _ in range(3):
        store.add(DOWN, project=None)

    assert _value(store, _builder(builder_class)) == pytest.approx(100.0)


@BUILDERS
def test_bool_label_value_is_percent_up(store, builder_class):
    for value in (UP, UP, UP, DOWN):
        store.add(value)

    assert _value(store, _builder(builder_class)) == pytest.approx(75.0)


@BUILDERS
def test_numeric_label_value_is_average(store, builder_class):
    # A numeric label stores ``value``; a star label stores ``rating``.
    store.add({"value": 2})
    store.add({"value": 4})
    store.add({"rating": 6})

    builder = _builder(builder_class, output_type="float")
    assert _value(store, builder) == pytest.approx(4.0)


@BUILDERS
def test_categorical_label_value_is_percent_holding_the_choice(store, builder_class):
    store.add({"selected": ["Good"]})
    store.add({"selected": ["Good", "Short"]})
    store.add({"selected": ["Bad"]})
    store.add({"selected": ["Short"]})

    builder = _builder(builder_class, output_type="str_list", choice="Good")
    assert _value(store, builder) == pytest.approx(50.0)


@BUILDERS
def test_deleted_and_out_of_window_scores_ignored(store, builder_class):
    store.add(UP)
    store.add(DOWN, deleted=1)
    # A CDC hard delete can keep the application's deleted = 0.
    store.add(DOWN, cdc_deleted=1)
    # A score live at version 1 and deleted at version 2 stays deleted: the
    # delete flags are read on the newest version, never on the older one.
    soft_deleted, hard_deleted = uuid4(), uuid4()
    store.add(DOWN, score_id=soft_deleted, version=1)
    store.add(DOWN, score_id=soft_deleted, version=2, deleted=1)
    store.add(DOWN, score_id=hard_deleted, version=1)
    store.add(DOWN, score_id=hard_deleted, version=2, cdc_deleted=1)
    store.add(DOWN, created_at=START - timedelta(minutes=1))
    # Half-open: a score at the window's end belongs to the next window.
    store.add(DOWN, created_at=END)

    assert _value(store, _builder(builder_class)) == pytest.approx(100.0)


@BUILDERS
def test_empty_window_is_no_value_not_zero(store, builder_class):
    # A "below 70%" alert must not fire on a window nobody scored.
    earlier = START - timedelta(hours=2)
    store.add(DOWN, created_at=earlier + timedelta(minutes=10))
    builder = _builder(builder_class)

    # The window holding only a thumbs-down reads 0, a real value...
    rows = store.run(
        builder.build_metric_value_query(
            SCORE_METRIC, earlier, earlier + timedelta(hours=1)
        )
    )
    assert rows[0]["value"] == pytest.approx(0.0)
    # ...and the window nobody scored reads no value.
    assert _value(store, builder) is None


@BUILDERS
def test_edited_score_counts_once_with_its_latest_value(store, builder_class):
    edited = uuid4()
    store.add(UP, score_id=edited, version=1)
    store.add(
        DOWN,
        score_id=edited,
        version=2,
        updated_at=INSIDE + timedelta(minutes=5),
    )
    store.add(UP)

    # Once, with its new value: (0 + 100) / 2. Both versions would read 66.7;
    # the old value would read 100.
    builder = _builder(builder_class)
    assert _value(store, builder) == pytest.approx(50.0)
    series = store.run(builder.build_time_series_query(SCORE_METRIC, START, END, 3600))
    assert [row["value"] for row in series] == [pytest.approx(50.0)]


@BUILDERS
def test_end_user_source_filter(store, builder_class):
    store.add(UP, source="end_user")
    store.add(DOWN, source="end_user")
    store.add(UP, source="human")
    store.add(UP, source="human")

    end_user = _builder(builder_class, filters={"score_source": "end_user"})
    assert _value(store, end_user) == pytest.approx(50.0)
    assert _value(store, _builder(builder_class)) == pytest.approx(75.0)


# ---------------------------------------------------------------------------
# Regression: the new parameters never reach the existing metric types
# ---------------------------------------------------------------------------

EXISTING_METRIC_TYPES = (
    "count_of_errors",
    "error_rates_for_function_calling",
    "error_free_session_rates",
    "service_provider_error_rates",
    "llm_api_failure_rates",
    "span_response_time",
    "llm_response_time",
    "token_usage",
    "daily_tokens_spent",
    "monthly_tokens_spent",
    "daily_cost",
    "evaluation_metrics",
)


@BUILDERS
@pytest.mark.parametrize("metric_type", EXISTING_METRIC_TYPES)
def test_existing_evaluation_metric_monitors_unchanged(builder_class, metric_type):
    common = {
        "project_id": str(PROJECT),
        "filters": {"observation_type": ["llm"]},
        "eval_config_id": str(uuid4()),
        "eval_output_type": "SCORE",
    }
    plain = builder_class(**common)
    with_score_fields = builder_class(
        **common,
        annotation_label_id=str(LABEL),
        annotation_output_type="bool",
    )
    for build in (
        lambda b: b.build_metric_value_query(metric_type, START, END),
        lambda b: b.build_historical_stats_query(metric_type, START, END, periods=1.0),
        lambda b: b.build_time_series_query(metric_type, START, END, 3600),
    ):
        expected_sql, expected_params = build(plain)
        sql, params = build(with_score_fields)
        assert sql == expected_sql
        assert params == expected_params
        assert "model_hub_score" not in sql
    if metric_type == "evaluation_metrics":
        sql, params = plain.build_metric_value_query(metric_type, START, END)
        assert "custom_eval_config_id" in sql
        assert params["eval_config_id"] == common["eval_config_id"]


# ---------------------------------------------------------------------------
# Serializer, builder construction and metric options (Postgres)
# ---------------------------------------------------------------------------


def _caller_request(user, organization, workspace):
    request = APIRequestFactory().post("/")
    request.user = user
    request.organization = organization
    request.workspace = workspace
    return request


def _label(organization, workspace, project, *, kind="thumbs_up_down", name=None):
    settings = {
        AnnotationTypeChoices.THUMBS_UP_DOWN.value: {},
        AnnotationTypeChoices.STAR.value: {"no_of_stars": 5},
        AnnotationTypeChoices.TEXT.value: {
            "placeholder": "Why?",
            "max_length": 200,
            "min_length": 1,
        },
        AnnotationTypeChoices.CATEGORICAL.value: {
            "rule_prompt": "",
            "multi_choice": False,
            "options": [{"label": "Good"}, {"label": "Bad"}],
            "auto_annotate": False,
            "strategy": None,
        },
    }[kind]
    return AnnotationsLabels.objects.create(
        name=name or f"helpfulness-{uuid4().hex[:8]}",
        type=kind,
        settings=settings,
        organization=organization,
        workspace=workspace,
        project=project,
    )


def _payload(organization, project, label, **changes):
    return {
        "organization": str(organization.id),
        "project": str(project.id),
        "name": f"Helpfulness drop {uuid4().hex[:6]}",
        "metric_type": SCORE_METRIC,
        "metric": str(label.id) if label is not None else None,
        "threshold_operator": "less_than",
        "threshold_type": "static",
        "critical_threshold_value": 50,
        "warning_threshold_value": 70,
        "notification_emails": [],
        "filters": {},
        **changes,
    }


def _serializer(user, organization, workspace, data):
    from tracer.serializers.monitor import UserAlertMonitorSerializer

    return UserAlertMonitorSerializer(
        data=data,
        context={"request": _caller_request(user, organization, workspace)},
    )


@pytest.mark.django_db
def test_serializer_rejects_label_of_other_project_or_org(
    user, organization, workspace, observe_project
):
    own = _label(organization, workspace, observe_project)
    accepted = _serializer(
        user, organization, workspace, _payload(organization, observe_project, own)
    )
    assert accepted.is_valid(), accepted.errors
    monitor = accepted.save()
    assert monitor.metric_type == SCORE_METRIC
    assert monitor.metric == str(own.id)

    other_project = Project.objects.create(
        name="Other observe project",
        organization=organization,
        workspace=workspace,
        model_type=observe_project.model_type,
        trace_type="observe",
    )
    other_project_label = _label(organization, workspace, other_project)
    other_org_label = _label(
        Organization.objects.create(name="Other organization"),
        None,
        observe_project,
    )
    for label in (other_project_label, other_org_label):
        refused = _serializer(
            user,
            organization,
            workspace,
            _payload(organization, observe_project, label),
        )
        assert not refused.is_valid()
        assert "metric" in refused.errors, refused.errors

    missing = _serializer(
        user, organization, workspace, _payload(organization, observe_project, None)
    )
    assert not missing.is_valid()
    assert "metric" in missing.errors, missing.errors


@pytest.mark.django_db
def test_serializer_refuses_text_labels_span_filters_and_bad_sources(
    user, organization, workspace, observe_project
):
    thumbs = _label(organization, workspace, observe_project)
    text = _label(organization, workspace, observe_project, kind="text")

    source_ok = _serializer(
        user,
        organization,
        workspace,
        _payload(
            organization,
            observe_project,
            thumbs,
            filters={"score_source": "end_user"},
        ),
    )
    assert source_ok.is_valid(), source_ok.errors
    assert source_ok.save().filters == {"score_source": "end_user"}

    cases = (
        ("metric", _payload(organization, observe_project, text)),
        (
            "filters",
            _payload(
                organization,
                observe_project,
                thumbs,
                filters={"observation_type": ["llm"]},
            ),
        ),
        (
            "filters",
            _payload(
                organization,
                observe_project,
                thumbs,
                filters={"score_source": "robot"},
            ),
        ),
    )
    for key, data in cases:
        refused = _serializer(user, organization, workspace, data)
        assert not refused.is_valid(), data
        assert key in refused.errors, refused.errors

    # A source filter belongs to a feedback-score monitor only.
    errors_metric = _serializer(
        user,
        organization,
        workspace,
        {
            **_payload(organization, observe_project, None),
            "metric_type": "count_of_errors",
            "metric": None,
            "threshold_operator": "greater_than",
            "critical_threshold_value": 10,
            "warning_threshold_value": 5,
            "filters": {"score_source": "end_user"},
        },
    )
    assert not errors_metric.is_valid()
    assert "filters" in errors_metric.errors, errors_metric.errors


@pytest.mark.django_db
def test_categorical_label_needs_one_of_its_options(
    user, organization, workspace, observe_project
):
    label = _label(organization, workspace, observe_project, kind="categorical")
    with_choice = _serializer(
        user,
        organization,
        workspace,
        _payload(organization, observe_project, label, threshold_metric_value="Good"),
    )
    assert with_choice.is_valid(), with_choice.errors

    for choice in (None, "Excellent"):
        refused = _serializer(
            user,
            organization,
            workspace,
            _payload(
                organization, observe_project, label, threshold_metric_value=choice
            ),
        )
        assert not refused.is_valid()
        assert "threshold_metric_value" in refused.errors, refused.errors


@pytest.mark.django_db
def test_builder_takes_label_type_from_the_label(
    organization, workspace, observe_project, user_alert_monitor
):
    from tracer.utils.monitor import MonitorConfigError, build_monitor_ch_builder

    cases = (
        ("thumbs_up_down", "bool"),
        ("star", "float"),
        ("categorical", "str_list"),
    )
    for kind, output_type in cases:
        label = _label(organization, workspace, observe_project, kind=kind)
        user_alert_monitor.metric_type = SCORE_METRIC
        user_alert_monitor.metric = str(label.id)
        user_alert_monitor.filters = {"score_source": "end_user"}
        builder = build_monitor_ch_builder(user_alert_monitor)
        assert builder.annotation_label_id == str(label.id)
        assert builder.annotation_output_type == output_type
        assert builder.score_source == "end_user"

    for junk in ("not-a-uuid", str(uuid4())):
        user_alert_monitor.metric = junk
        with pytest.raises(MonitorConfigError):
            build_monitor_ch_builder(user_alert_monitor)


@pytest.mark.django_db
def test_metric_options_list_this_projects_labels(
    auth_client, organization, workspace, observe_project
):
    thumbs = _label(organization, workspace, observe_project)
    categorical = _label(organization, workspace, observe_project, kind="categorical")
    text = _label(organization, workspace, observe_project, kind="text")
    other_project = Project.objects.create(
        name="Elsewhere",
        organization=organization,
        workspace=workspace,
        model_type=observe_project.model_type,
        trace_type="observe",
    )
    elsewhere = _label(organization, workspace, other_project)

    response = auth_client.get(
        "/tracer/user-alerts/metric-options/",
        {"project_id": str(observe_project.id)},
    )
    assert response.status_code == 200, response.content
    options = response.json()["result"]
    by_id = {option["id"]: option for option in options}

    assert by_id[str(thumbs.id)]["metric_type"] == SCORE_METRIC
    assert by_id[str(thumbs.id)]["output_type"] == "thumbs_up_down"
    assert by_id[str(categorical.id)]["choices"] == ["Good", "Bad"]
    assert str(text.id) not in by_id
    assert str(elsewhere.id) not in by_id
    # The metric type itself is not a system metric option.
    assert SCORE_METRIC not in by_id


# ---------------------------------------------------------------------------
# A categorical monitor whose saved option left the label (live ClickHouse)
# ---------------------------------------------------------------------------


def _categorical_monitor(monitor, label, choice="Good"):
    monitor.metric_type = SCORE_METRIC
    monitor.metric = str(label.id)
    monitor.threshold_metric_value = choice
    monitor.filters = {}
    return monitor


def _score_monitor_value(store, monitor):
    from tracer.utils.monitor import build_monitor_ch_builder

    builder = build_monitor_ch_builder(monitor)
    return _value(store, builder)


def _seed_choices(store, monitor, label):
    for selected in (["Good"], ["Bad"]):
        store.add(
            {"selected": selected},
            project=monitor.project_id,
            label=label.id,
        )


@pytest.mark.django_db
def test_categorical_option_still_present_reads_its_share(
    store, organization, workspace, observe_project, user_alert_monitor
):
    label = _label(organization, workspace, observe_project, kind="categorical")
    monitor = _categorical_monitor(user_alert_monitor, label)
    _seed_choices(store, monitor, label)

    assert _score_monitor_value(store, monitor) == pytest.approx(50.0)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "options_after",
    [["Great", "Bad"], ["Bad", "Okay"]],
    ids=["renamed", "removed"],
)
def test_categorical_option_gone_from_label_reads_no_value(
    store,
    organization,
    workspace,
    observe_project,
    user_alert_monitor,
    options_after,
):
    from structlog.testing import capture_logs

    label = _label(organization, workspace, observe_project, kind="categorical")
    monitor = _categorical_monitor(user_alert_monitor, label)

    # The label's options change after the monitor was saved with "Good",
    # and the window's scores pick from the current options.
    label.settings = {
        **label.settings,
        "options": [{"label": option} for option in options_after],
    }
    label.save()
    for option in options_after:
        store.add(
            {"selected": [option]},
            project=monitor.project_id,
            label=label.id,
        )

    # Scores exist in the window, yet the saved option is no longer one of
    # the label's: no value (no alert on missing data), never a silent 0.
    with capture_logs() as records:
        assert _score_monitor_value(store, monitor) is None
    missing = [
        record
        for record in records
        if record.get("event") == "monitor_feedback_option_not_in_label"
    ]
    assert len(missing) == 1, records
    assert missing[0]["monitor_id"] == str(monitor.id)
    assert missing[0]["label_id"] == str(label.id)
    # The option text is the customer's words: never logged.
    assert "Good" not in str(missing[0])
