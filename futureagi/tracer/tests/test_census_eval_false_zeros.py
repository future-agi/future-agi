"""
Tests for the ``census_eval_false_zeros`` management command.

Before the eval-quality fix, an eval entry with no valid result (errored,
skipped, pending, a late span's eval, or an empty output) was counted as a
zero: ``score_evals`` divided by every entry and scored an ``error`` output as
0, and the dashboard graphs averaged or counted those entries as failures.
The census reads the stored EvalLogger rows, recomputes each eval's value with
the fixed rules, and prints, per eval (custom eval config) and its template,
how many rows showed a false zero and what the average should be. It only
reads: no stored result is changed.
"""

import uuid
from datetime import timedelta
from io import StringIO

import pytest  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402
from django.utils import timezone  # noqa: E402

# Break the import cycle (see test_eval_logger_schema.py for the canonical
# comment).
import model_hub.tasks  # noqa: F401
from model_hub.models.evals_metric import EvalTemplate  # noqa: E402
from tracer.models.custom_eval_config import CustomEvalConfig  # noqa: E402
from tracer.models.observation_span import (  # noqa: E402
    EvalLogger,
    EvalTargetType,
    ObservationSpan,
)

COMMAND = "census_eval_false_zeros"
LATE_KEY = "fi.trial.after_deadline"


def _make_config(project, organization, workspace, name, output_type):
    template = EvalTemplate.objects.create(
        name=f"Template {name}",
        description="",
        organization=organization,
        workspace=workspace,
        config={"output": output_type},
    )
    config = CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=template,
        config={},
        mapping={},
        filters={},
    )
    return template, config


def _make_span(project, trace, attributes=None):
    return ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="Census Span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        span_attributes=attributes or {},
    )


def _make_row(span, config, **kwargs):
    return EvalLogger.objects.create(
        target_type=EvalTargetType.SPAN,
        observation_span=span,
        trace=span.trace,
        custom_eval_config=config,
        **kwargs,
    )


def _run(*args):
    out = StringIO()
    call_command(COMMAND, *args, stdout=out)
    return out.getvalue()


def _parse(line):
    return dict(part.split("=", 1) for part in line.split())


def _config_lines(output):
    """``{config_id: {key: value}}`` for every per-eval line."""
    lines = {}
    for line in output.splitlines():
        fields = _parse(line)
        if "config_id" in fields:
            lines[fields["config_id"]] = fields
    return lines


def _stored(model_rows):
    return sorted(
        (
            str(r.id),
            r.updated_at,
            r.status,
            r.error,
            r.output_float,
            r.output_bool,
            r.output_str,
            r.skipped_reason,
            r.deleted,
        )
        for r in model_rows
    )


@pytest.fixture
def census_rows(project, organization, workspace, trace):
    """A score eval, a pass/fail eval and an eval that only ever errored."""
    score_template, score = _make_config(
        project, organization, workspace, "Score eval", "score"
    )
    pf_template, passfail = _make_config(
        project, organization, workspace, "Pass fail eval", "Pass/Fail"
    )
    err_template, errored_only = _make_config(
        project, organization, workspace, "Errored eval", "score"
    )
    late = _make_span(project, trace, {LATE_KEY: True})

    def span():
        return _make_span(project, trace)

    # Score eval: one normal 0.8, one genuine 0.0, then four false zeros.
    _make_row(span(), score, status="completed", output_float=0.8)
    _make_row(span(), score, status="completed", output_float=0.0)
    _make_row(span(), score, status="errored", error=True, error_message="boom")
    _make_row(
        span(), score, status="skipped", skipped_reason="mapped attribute missing"
    )
    _make_row(span(), score, status="pending")
    _make_row(late, score, status="completed", output_float=0.0)

    # Pass/fail eval: one pass, one genuine fail, one errored ``error`` output.
    _make_row(span(), passfail, status="completed", output_bool=True)
    _make_row(span(), passfail, status="completed", output_bool=False)
    _make_row(span(), passfail, status="errored", error=True, output_str="error")

    # An eval whose only entry errored: shown as 0, should be not scored.
    _make_row(span(), errored_only, status="errored", error=True)

    return {
        "score": (score_template, score),
        "passfail": (pf_template, passfail),
        "errored_only": (err_template, errored_only),
    }


@pytest.mark.integration
@pytest.mark.django_db
class TestCensusEvalFalseZeros:
    def test_counts_false_zeros_by_eval_and_template(self, census_rows):
        output = _run()
        lines = _config_lines(output)

        template, config = census_rows["score"]
        score = lines[str(config.id)]
        assert score["template_id"] == str(template.id)
        assert score["rows"] == "6"
        assert score["scored"] == "2"
        assert score["genuine_zero"] == "1"
        assert score["false_zero"] == "4"
        assert score["error"] == "1"
        assert score["skipped"] == "1"
        assert score["pending"] == "1"
        assert score["not_assessed"] == "1"
        # Old: (80 + 0 + 0) / 6 rows; fixed: (80 + 0) / 2 scored rows.
        assert float(score["old_avg"]) == pytest.approx(13.33)
        assert float(score["corrected_avg"]) == pytest.approx(40.0)
        assert score["changed"] == "true"

        template, config = census_rows["passfail"]
        passfail = lines[str(config.id)]
        assert passfail["template_id"] == str(template.id)
        assert passfail["rows"] == "3"
        assert passfail["scored"] == "2"
        assert passfail["genuine_zero"] == "1"
        assert passfail["false_zero"] == "1"
        assert passfail["error"] == "1"
        assert float(passfail["old_avg"]) == pytest.approx(33.33)
        assert float(passfail["corrected_avg"]) == pytest.approx(50.0)

        template, config = census_rows["errored_only"]
        errored = lines[str(config.id)]
        assert errored["rows"] == "1"
        assert errored["scored"] == "0"
        assert errored["false_zero"] == "1"
        assert float(errored["old_avg"]) == 0
        assert errored["corrected_avg"] == "none"
        assert errored["changed"] == "true"

        first = output.splitlines()[0]
        assert _parse(first) == {
            "evals": "3",
            "rows": "10",
            "false_zero_rows": "6",
            "affected_evals": "3",
        }

    def test_genuine_zeros_and_normal_results_are_not_false_zeros(
        self, project, organization, workspace, trace
    ):
        _, config = _make_config(project, organization, workspace, "Clean", "score")
        _make_row(
            _make_span(project, trace), config, status="completed", output_float=0.0
        )
        _make_row(
            _make_span(project, trace), config, status="completed", output_float=1.0
        )

        lines = _config_lines(_run())

        clean = lines[str(config.id)]
        assert clean["rows"] == "2"
        assert clean["scored"] == "2"
        assert clean["genuine_zero"] == "1"
        assert clean["false_zero"] == "0"
        assert float(clean["old_avg"]) == pytest.approx(50.0)
        assert float(clean["corrected_avg"]) == pytest.approx(50.0)
        assert clean["changed"] == "false"

    def test_only_affected_leaves_out_unchanged_evals(
        self, census_rows, project, organization, workspace, trace
    ):
        _, clean = _make_config(project, organization, workspace, "Clean", "score")
        _make_row(
            _make_span(project, trace), clean, status="completed", output_float=0.5
        )

        lines = _config_lines(_run("--only-affected"))

        assert str(clean.id) not in lines
        assert str(census_rows["score"][1].id) in lines

    def test_an_empty_database_prints_zero_counts(self, db):
        output = _run()

        assert _parse(output.splitlines()[0]) == {
            "evals": "0",
            "rows": "0",
            "false_zero_rows": "0",
            "affected_evals": "0",
        }

    def test_it_never_writes(self, census_rows):
        before = _stored(EvalLogger.all_objects.all())
        assert len(before) == 10

        with CaptureQueriesContext(connection) as queries:
            output = _run()

        assert "false_zero=" in output
        statements = [q["sql"].lstrip().upper() for q in queries]
        assert statements, "the census read nothing"
        # A streamed read declares a server-side cursor over a SELECT.
        reads = ("SELECT", "WITH", "DECLARE", "FETCH", "CLOSE")
        assert all(s.startswith(reads) for s in statements), statements
        assert _stored(EvalLogger.all_objects.all()) == before
