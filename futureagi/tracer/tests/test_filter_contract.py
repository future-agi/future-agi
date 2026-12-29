import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from clickhouse_connect.driver.binding import finalize_query
from rest_framework import serializers

from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.utils.constants import (
    LIST_OPS,
    NO_VALUE_OPS,
    RANGE_OPS,
    SPAN_ATTR_ALLOWED_OPS,
)
from tracer.utils.filter_operators import (
    FILTER_COLUMN_TYPES,
    FILTER_TYPE_ALLOWED_OPS,
    SESSION_NUMERIC_MEMBERSHIP_COLUMNS,
    filter_op_is_allowed,
    load_filter_contract,
    normalize_filter_type,
)
from tracer.utils.helper import validate_filters_helper


def _span_filter(filter_type, filter_op, filter_value):
    return {
        "column_id": "contract_attr",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": filter_type,
            "filter_op": filter_op,
            "filter_value": filter_value,
        },
    }


def _normal_filter(filter_type, filter_op, filter_value):
    return {
        "column_id": f"contract_{filter_type}",
        "filter_config": {
            "col_type": "NORMAL",
            "filter_type": filter_type,
            "filter_op": filter_op,
            "filter_value": filter_value,
        },
    }


def _sample_value(filter_type, filter_op):
    if filter_op in NO_VALUE_OPS:
        return None
    if filter_op in RANGE_OPS:
        if filter_type == "datetime":
            return ["2026-05-01T00:00:00.000Z", "2026-05-02T00:00:00.000Z"]
        return ["1", "2"]
    if filter_op in LIST_OPS:
        return [True, False] if filter_type == "boolean" else ["alpha", "beta"]
    if filter_type == "number":
        return "10"
    if filter_type == "boolean":
        return True
    if filter_type == "datetime":
        return "2026-05-01T00:00:00.000Z"
    if filter_type == "array":
        return ["alpha"]
    return "alpha"


class TestFilterContract:
    def test_installed_package_loads_metric_contract_without_repo_source(
        self, tmp_path
    ):
        """A fresh import must exercise the shipped fallback, not api_contracts/."""
        tracer_root = Path(__file__).resolve().parents[1]
        site_packages = tmp_path / "site-packages"
        package = site_packages / "tracer"
        (package / "utils").mkdir(parents=True)
        (package / "contracts").mkdir()
        (package / "__init__.py").touch()
        (package / "utils" / "__init__.py").touch()
        for name in (
            "filter_operators.py",
            "attribute_suggestion_contract.py",
            "skill_files_read.py",
        ):
            shutil.copyfile(tracer_root / "utils" / name, package / "utils" / name)
        shutil.copyfile(
            tracer_root / "contracts" / "filter_contract.json",
            package / "contracts" / "filter_contract.json",
        )
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import json, sys; sys.path.insert(0, sys.argv[1]); "
                "from tracer.utils import filter_operators as filters; "
                "assert filters.__file__.startswith(sys.argv[1]); "
                "assert 'METRIC_FIELD' in filters.FILTER_COLUMN_TYPES; "
                "assert filters.normalize_col_type('metric') == 'METRIC_FIELD'; "
                "print(json.dumps(filters.load_filter_contract()))",
                str(site_packages),
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == load_filter_contract()

    def test_metric_family_is_additive_and_uses_canonical_operator_names(self):
        from tracer.utils.filter_operators import normalize_col_type

        assert "METRIC_FIELD" in FILTER_COLUMN_TYPES
        assert normalize_col_type("metric") == "METRIC_FIELD"
        assert "gt" not in FILTER_TYPE_ALLOWED_OPS["number"]
        assert "greater_than" in FILTER_TYPE_ALLOWED_OPS["number"]

    def test_contract_exports_canonical_span_attribute_ops(self):
        assert "not_between" in SPAN_ATTR_ALLOWED_OPS["number"]
        assert "not_in_between" not in SPAN_ATTR_ALLOWED_OPS["number"]
        assert FILTER_TYPE_ALLOWED_OPS["number"] == SPAN_ATTR_ALLOWED_OPS["number"]

    @pytest.mark.parametrize("filter_op", ["in", "not_in"])
    @pytest.mark.parametrize("column_id", sorted(SESSION_NUMERIC_MEMBERSHIP_COLUMNS))
    def test_numeric_membership_requires_explicit_session_scope(
        self,
        filter_op,
        column_id,
    ):
        assert filter_op not in FILTER_TYPE_ALLOWED_OPS["number"]
        assert not filter_op_is_allowed(
            "number",
            filter_op,
            column_id=column_id,
            column_type="SYSTEM_METRIC",
        )
        assert filter_op_is_allowed(
            "number",
            filter_op,
            column_id=column_id,
            column_type="SYSTEM_METRIC",
            allow_session_numeric_membership=True,
        )

    @pytest.mark.parametrize("filter_op", ["in", "not_in"])
    @pytest.mark.parametrize(
        "column_type",
        ["SPAN_ATTRIBUTE", "EVAL_METRIC", "NORMAL", None],
    )
    def test_session_numeric_membership_opt_in_requires_system_metric(
        self,
        filter_op,
        column_type,
    ):
        assert not filter_op_is_allowed(
            "number",
            filter_op,
            column_id="duration",
            column_type=column_type,
            allow_session_numeric_membership=True,
        )

    @pytest.mark.parametrize("filter_op", ["in", "not_in"])
    def test_session_numeric_membership_opt_in_rejects_other_columns(
        self,
        filter_op,
    ):
        assert not filter_op_is_allowed(
            "number",
            filter_op,
            column_id="latency_ms",
            column_type="SYSTEM_METRIC",
            allow_session_numeric_membership=True,
        )

    def test_contract_does_not_publish_operator_aliases(self):
        assert "aliases" not in load_filter_contract()["operators"]

    def test_contract_exports_all_canonical_column_types(self):
        assert {
            "SYSTEM_METRIC",
            "SPAN_ATTRIBUTE",
            "EVAL_METRIC",
            "ANNOTATION",
            "VOICE_ANNOTATION",
            "NORMAL",
        }.issubset(FILTER_COLUMN_TYPES)

    def test_field_type_aliases_are_contract_backed(self):
        assert normalize_filter_type("string") == "text"
        assert normalize_filter_type("float") == "number"
        assert normalize_filter_type("timestamp") == "datetime"

    @pytest.mark.parametrize(
        "filter_type,filter_op",
        [
            (filter_type, filter_op)
            for filter_type, ops in SPAN_ATTR_ALLOWED_OPS.items()
            for filter_op in sorted(ops)
        ],
    )
    def test_all_span_attribute_contract_ops_validate(self, filter_type, filter_op):
        value = _sample_value(filter_type, filter_op)
        out = validate_filters_helper([_span_filter(filter_type, filter_op, value)])
        assert out[0]["filter_config"]["filter_op"] == filter_op

    @pytest.mark.parametrize(
        "filter_type,filter_op",
        [
            (filter_type, filter_op)
            for filter_type, ops in FILTER_TYPE_ALLOWED_OPS.items()
            for filter_op in sorted(ops)
        ],
    )
    def test_all_filter_type_contract_ops_validate(self, filter_type, filter_op):
        value = _sample_value(filter_type, filter_op)
        out = validate_filters_helper([_normal_filter(filter_type, filter_op, value)])
        assert out[0]["filter_config"]["filter_op"] == filter_op

    @pytest.mark.parametrize(
        "filter_type,filter_op",
        [
            (filter_type, filter_op)
            for filter_type, ops in SPAN_ATTR_ALLOWED_OPS.items()
            for filter_op in sorted(ops)
        ],
    )
    def test_all_span_attribute_contract_ops_translate_to_clickhouse(
        self, filter_type, filter_op
    ):
        value = _sample_value(filter_type, filter_op)
        builder = ClickHouseFilterBuilder(
            query_mode=ClickHouseFilterBuilder.QUERY_MODE_SPAN
        )

        where, params = builder.translate([_span_filter(filter_type, filter_op, value)])

        assert where
        assert "span_attr_" in where
        # The attribute key is bound, not inlined: assert it on the parameter
        # and on the query the database actually receives.
        assert params["attr_key_1"] == "contract_attr"
        assert "contract_attr" in finalize_query(where, params)
        if filter_op in NO_VALUE_OPS:
            # A valueless op binds the key and nothing else.
            assert params == {"attr_key_1": "contract_attr"}
        else:
            # The key param is always present now, so `assert params` would be
            # vacuous; a value must be bound on top of it.
            assert len(params) > 1

    @pytest.mark.parametrize(
        "column_id,filter_type,filter_op",
        [
            ("latency_ms", "number", filter_op)
            for filter_op in sorted(FILTER_TYPE_ALLOWED_OPS["number"])
        ]
        + [
            ("status", "text", filter_op)
            for filter_op in sorted(FILTER_TYPE_ALLOWED_OPS["text"])
        ],
    )
    def test_system_metric_contract_ops_translate_to_clickhouse(
        self, column_id, filter_type, filter_op
    ):
        builder = ClickHouseFilterBuilder(
            query_mode=ClickHouseFilterBuilder.QUERY_MODE_SPAN
        )
        value = _sample_value(filter_type, filter_op)

        where, params = builder.translate(
            [
                {
                    "column_id": column_id,
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": filter_type,
                        "filter_op": filter_op,
                        "filter_value": value,
                    },
                }
            ]
        )

        assert where
        assert "0 = 1" not in where
        if filter_op in NO_VALUE_OPS:
            assert params == {}
        else:
            assert params

    @pytest.mark.parametrize(
        "legacy_op,value",
        [
            ("is", "alpha"),
            ("is_not", "alpha"),
            ("equal_to", "alpha"),
            ("not_equal_to", "alpha"),
            ("not_in_between", ["1", "2"]),
        ],
    )
    def test_span_attribute_rejects_legacy_wire_ops(self, legacy_op, value):
        filter_type = "number" if legacy_op == "not_in_between" else "text"
        with pytest.raises(serializers.ValidationError):
            validate_filters_helper([_span_filter(filter_type, legacy_op, value)])

    def test_span_attribute_clickhouse_rejects_legacy_wire_ops(self):
        builder = ClickHouseFilterBuilder(
            query_mode=ClickHouseFilterBuilder.QUERY_MODE_SPAN
        )

        with pytest.raises(ValueError):
            builder.translate([_span_filter("number", "not_in_between", ["1", "2"])])

    def test_attribute_key_budget_matches_serializer_and_error_code(self):
        from tfc.utils.api_errors import ApiErrorCode
        from tracer.serializers.trace import (
            MAX_ATTRIBUTE_KEY_BYTES,
            MAX_ATTRIBUTE_KEY_CHARS,
            MAX_ATTRIBUTE_KEYS,
        )

        budget = load_filter_contract()["limits"]["attributeKeys"]
        assert budget["maxKeys"] == MAX_ATTRIBUTE_KEYS
        assert budget["maxKeyChars"] == MAX_ATTRIBUTE_KEY_CHARS
        assert budget["totalMaxUtf8Bytes"] == MAX_ATTRIBUTE_KEY_BYTES
        assert budget["overBudgetCode"] == ApiErrorCode.ATTRIBUTE_KEYS_OVER_BUDGET.value
