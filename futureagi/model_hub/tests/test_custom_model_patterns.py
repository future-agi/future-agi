"""Offline contracts, ORM-selection doubles and SQL semantics (SQLite, not PG).

No application bootstrap or services; AST-compile production definitions unchanged.
"""
import ast
import json
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from model_hub.tests.test_custom_model_price_validation import CONTRACTS, CONTRACT_NAMES, payload_for, load_handler

ROOT = Path(__file__).resolve().parents[3]

@pytest.mark.parametrize("name", CONTRACT_NAMES)
@pytest.mark.parametrize("pattern", ["", "acme-*", "*", "org/*/v*", "literal_%.*", "a" * 200])
def test_contract_roundtrip(name, pattern):
    serializer = CONTRACTS[name](data=payload_for(name, match_pattern=pattern, match_priority=-4))
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["match_pattern"] == pattern
    assert serializer.validated_data["match_priority"] == -4

@pytest.mark.parametrize("name", CONTRACT_NAMES)
@pytest.mark.parametrize("pattern", ["a" * 201, "acme-?", "acme-[ab]", "a\nb", "a b"])
def test_invalid_patterns(name, pattern):
    serializer = CONTRACTS[name](data=payload_for(name, match_pattern=pattern))
    assert not serializer.is_valid()
    assert "match_pattern" in serializer.errors

@pytest.mark.parametrize("name", CONTRACT_NAMES)
@pytest.mark.parametrize("priority", [1.5, 2147483648, -2147483649])
def test_invalid_priority(name, priority):
    serializer = CONTRACTS[name](data=payload_for(name, match_priority=priority))
    assert not serializer.is_valid()

class Rows(list):
    def filter(self, **kwargs):
        return Rows(row for row in self if all(getattr(row, k) == v for k, v in kwargs.items()))
    def exclude(self, **kwargs):
        return Rows(row for row in self if not all(getattr(row, k) == v for k, v in kwargs.items()))
    def order_by(self, *fields):
        result = Rows(self)
        for field in reversed(fields):
            result.sort(key=lambda row: getattr(row, field.lstrip('-')), reverse=field.startswith('-'))
        return result
    def first(self):
        return self[0] if self else None


def row(id, name="pricing-rule", pattern="acme-*", priority=0, created=1, org="org", deleted=False):
    return SimpleNamespace(id=id, user_model_id=name, match_pattern=pattern, match_priority=priority,
                           created_at=created, organization_id=org, deleted=deleted,
                           input_token_cost=float(id), output_token_cost=2.0)

CASES = [
    ([row(1)], "acme-v1", 1),
    ([row(1)], "other", None),
    ([row(1, pattern="*", priority=99), row(2, name="acme-v1", pattern="")], "acme-v1", 2),
    ([row(1), row(2, priority=5)], "acme-v1", 2),
    ([row(1, pattern="*"), row(2, pattern="acme-*")], "acme-v1", 2),
    ([row(1, created=2), row(2, created=1)], "acme-v1", 2),
    ([row(2), row(1)], "acme-v1", 1),
    ([row(1, pattern="org/*/v*")], "org/team/v2", 1),
    ([row(1, pattern="x_%.*")], "x_A.z", None),
    ([row(1, pattern="x_%.*")], "x_%.z", 1),
    ([row(1, pattern=r"x\*")], r"x\abc", 1),
    ([row(1, org="other")], "acme-v1", None),
    ([row(1, deleted=True)], "acme-v1", None),
    ([row(1, pattern="")], "anything", None),
    # Duplicate exact names use the same ranking as wildcard candidates / Go SQL.
    ([row(1, name="acme-v1", priority=0), row(2, name="acme-v1", priority=5)], "acme-v1", 2),
    ([row(1, name="acme-v1", pattern="*"), row(2, name="acme-v1", pattern="acme-*")], "acme-v1", 2),
    ([row(1, name="acme-v1", created=2), row(2, name="acme-v1", created=1)], "acme-v1", 2),
    ([row(2, name="acme-v1"), row(1, name="acme-v1")], "acme-v1", 1),
]

def otel_namespace(rows):
    path = ROOT / "futureagi/tracer/utils/otel.py"
    tree = ast.parse(path.read_text())
    names = {"_custom_price_pattern_matches", "_select_custom_pricing_model", "calculate_cost_from_tokens", "_catalog_pricing_model"}
    body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    cache_data = {}
    manager = Rows(r for r in rows if not r.deleted)
    namespace = dict(re=re, CustomAIModel=SimpleNamespace(no_workspace_objects=manager, objects=manager, DoesNotExist=LookupError),
                     model_cost={}, cost_per_token=Mock(return_value=(3, 4)), logger=Mock(),
                     get_current_workspace=lambda: None, workspace_scope_is_empty=lambda: False,
                     cache=SimpleNamespace(get=cache_data.get, set=lambda k, v, timeout=None: cache_data.update({k: v})))
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    return namespace

@pytest.mark.parametrize("rows,model,winner", CASES)
def test_django_selection_and_cost(rows, model, winner):
    ns = otel_namespace(rows)
    selected = ns["_select_custom_pricing_model"]("org", model)
    assert (selected.id if selected else None) == winner
    cost = ns["calculate_cost_from_tokens"](1_000_000, 500_000, model, "org")
    assert cost == (winner + 1 if winner else 0)
    assert ns["calculate_cost_from_tokens"](1_000_000, 500_000, model, "org") == cost
    assert ns["calculate_cost_from_tokens"](1_000_000, 0, model, "isolated") == 0

@pytest.mark.parametrize("rows,model,winner", CASES)
def test_collector_sql_selection(rows, model, winner):
    source = (ROOT / "fi-collector/pkg/pricing/custom.go").read_text()
    query = re.search(r"const customPricingQuery = `(.+?)`", source, re.S).group(1)
    # The Postgres-only price-history column (json_agg) does not affect selection.
    query = re.sub(r",\s*COALESCE\(\(.+?'\[\]'\)::text", "", query, count=1, flags=re.S)
    with sqlite3.connect(":memory:") as db:
        db.create_function("char_length", 1, len)
        db.create_function("split_part", 3, lambda s, sep, n: s.split(sep)[n - 1])
        db.execute("PRAGMA case_sensitive_like=ON")
        db.execute("CREATE TABLE accounts_workspace (id, organization_id, is_default)")
        db.execute("INSERT INTO accounts_workspace VALUES ('workspace', 'org', false)")
        db.execute("CREATE TABLE model_hub_customaimodel (id, user_model_id, match_pattern, match_priority, created_at, organization_id, deleted, input_token_cost, output_token_cost, workspace_id)")
        for r in rows:
            db.execute("INSERT INTO model_hub_customaimodel VALUES (?,?,?,?,?,?,?,?,?,?)", (*vars(r).values(), "workspace"))
        query = query.replace("$1", ":org").replace("$2", ":model").replace("$3", ":workspace")
        result = db.execute(query, dict(org="org", model=model, workspace="workspace")).fetchone()
    assert (result[0] if result else None) == winner


@pytest.mark.parametrize("tokens,field", [((2, 0), "input_token_cost"), ((0, 2), "output_token_cost")])
def test_finite_per_million_rates_are_scaled_before_multiplication(tokens, field):
    rule = row(1)
    setattr(rule, field, 1e308)
    price = otel_namespace([rule])["calculate_cost_from_tokens"]
    assert price(*tokens, "acme-v1", "org") == pytest.approx(2e302)


def test_catalog_wins_without_custom_lookup():
    ns = otel_namespace([])
    ns["model_cost"] = {"catalog": {"input": 1}}
    assert ns["calculate_cost_from_tokens"](100, 100, "catalog", "org") == 7


def test_price_edit_persists_pattern_and_priority_without_credentials():
    from tfc.utils.general_methods import GeneralMethods
    model = row(1)
    model.provider = "openai"
    model.save = Mock()
    qs = Mock()
    qs.return_value.get.return_value = model
    handler = load_handler("EditCustomModel", "patch", _custom_ai_model_queryset=qs,
                           submitted_config_not_valid=lambda *a, **k: False)
    request = SimpleNamespace(method="PATCH", data=payload_for(CONTRACT_NAMES[1], match_pattern="new-*", match_priority=7))
    response = handler(SimpleNamespace(_gm=GeneralMethods()), request)
    assert response.status_code == 200
    assert model.match_pattern == "new-*"
    assert model.match_priority == 7
    model.save.assert_called_once()


def test_create_persists_matching_fields():
    from tfc.utils.general_methods import GeneralMethods
    database = Mock()
    database.objects.create.return_value = SimpleNamespace(id="created", organization_id="org")
    queryset = Mock()
    queryset.return_value.filter.return_value.exists.return_value = False
    handler = load_handler(
        "CustomAIModelCreateView", "post", CustomAIModel=database,
        get_request_organization=lambda request: "org", request_workspace=lambda request: "workspace",
        _custom_ai_model_queryset=queryset, submitted_config_not_valid=lambda *a, **k: False,
        model_key_missing=lambda *a: False, _checked_config=lambda provider, config: config,
        validate_model_working=Mock(return_value=None), logger=Mock(), get_error_message=lambda code: code,
    )
    request = SimpleNamespace(method="POST", user="user", data=payload_for(
        CONTRACT_NAMES[0], input_token_cost=1, output_token_cost=2,
        match_pattern="acme-*", match_priority=9, config_json={"key": "test-placeholder"},
    ))
    response = handler(SimpleNamespace(_gm=GeneralMethods(), request=request), request)
    assert response.status_code == 200, response.data
    saved = database.objects.create.call_args.kwargs
    assert saved["match_pattern"] == "acme-*"
    assert saved["match_priority"] == 9
    assert saved["organization"] == "org"
    assert saved["workspace"] == "workspace"


def test_model_and_migration_field_contract():
    from django.core.validators import RegexValidator
    from django.db import models, migrations
    from django.core.exceptions import ValidationError
    namespace = dict(RegexValidator=RegexValidator, models=models, migrations=migrations)
    path = ROOT / "futureagi/model_hub/migrations/0171_custom_model_match_pattern.py"
    exec(compile(path.read_text(), str(path), "exec"), namespace)
    migration = namespace["Migration"]
    assert migration.dependencies == [("model_hub", "0170_queueitem_telemetry_identity")]
    fields = {op.name: op.field for op in migration.operations}
    assert fields["match_pattern"].default == ""
    assert fields["match_priority"].default == 0
    for bad in ["a" * 201, "a\n", "a?", "[ab]"]:
        with pytest.raises(ValidationError):
            fields["match_pattern"].clean(bad, None)
    tree = ast.parse((ROOT / "futureagi/model_hub/models/custom_models.py").read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "CustomAIModel")
    for node in cls.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id in fields:
            field = eval(compile(ast.Expression(node.value), "model", "eval"), namespace)
            assert field.deconstruct()[1:] == fields[node.targets[0].id].deconstruct()[1:]


def test_list_serializers_expose_matching_fields():
    path = ROOT / "futureagi/model_hub/serializers/custom_models.py"
    tree = ast.parse(path.read_text())
    for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
        meta = next(n for n in cls.body if isinstance(n, ast.ClassDef) and n.name == "Meta")
        fields = next(ast.literal_eval(n.value) for n in meta.body if isinstance(n, ast.Assign) and n.targets[0].id == "fields")
        assert {"match_pattern", "match_priority"} <= set(fields)


@pytest.mark.parametrize("model,router,exact,want", [
    # A scoped exact rule overrides even an exact (not provider-stripped) catalog key.
    ("gpt-4o", False, True, 1.4985),
    ("gpt-4o", True, True, 1.4985),
    # Same inputs/rates as Go TestPricerPatternFallbackPrecedence.
    ("openai/gpt-4o", False, False, 0.0075),
    ("openai/gpt-4o", True, False, 0.009),
    ("anthropic/claude-haiku-4.5", True, False, 0.0035),
    ("openai/gpt-4o", False, True, 1.4985),
    ("openai/gpt-4o", True, True, 1.4985),
    ("acme/unknown", False, False, 1.4985),
    ("acme/unknown", True, False, 1.4985),
    ("reseller/gpt-4o", False, False, 1.4985),
])
def test_catalog_fallback_precedence_matches_go(model, router, exact, want):
    rule = row(1, name=model if exact else "rule", pattern="*")
    rule.input_token_cost = rule.output_token_cost = 999
    ns = otel_namespace([rule])
    ns["model_cost"] = json.loads((
        ROOT / "fi-collector/pkg/pricing/testdata/prices_openrouter_fixture.json"
    ).read_text())
    ns["cost_per_token"] = lambda model, prompt_tokens, completion_tokens: (
        prompt_tokens * ns["model_cost"][model]["input_cost_per_token"],
        completion_tokens * ns["model_cost"][model]["output_cost_per_token"],
    )
    for _ in range(2):
        kwargs = {"via_openrouter": True} if router else {}
        assert ns["calculate_cost_from_tokens"](1000, 500, model, "org", **kwargs) == pytest.approx(want)


@pytest.mark.parametrize("model", [123, ["acme-v1"], {"model": "acme-v1"}])
def test_non_string_model_is_unpriceable(model):
    ns = otel_namespace([row(1)])
    assert ns["calculate_cost_from_tokens"](1000, 500, model, "org") == 0


def test_scoped_manager_and_workspace_cache_isolation():
    a, b = row(1), row(2)
    ns = otel_namespace([a, b])
    for workspace, visible, want in [("B", [b], 2), ("A", [], 0), ("C", [a], 1), ("B", [b], 2)]:
        ns["get_current_workspace"] = lambda: SimpleNamespace(id=workspace)
        ns["CustomAIModel"].objects = Rows(visible)
        assert ns["calculate_cost_from_tokens"](1_000_000, 0, "acme-v1", "org") == want


def test_empty_workspace_scope_cannot_reuse_background_cache():
    ns = otel_namespace([row(1)])
    assert ns["calculate_cost_from_tokens"](1_000_000, 0, "acme-v1", "org") == 1
    ns["workspace_scope_is_empty"] = lambda: True
    ns["CustomAIModel"].objects = Rows()
    assert ns["calculate_cost_from_tokens"](1_000_000, 0, "acme-v1", "org") == 0


@pytest.mark.parametrize("mutation,want", [
    ("INSERT INTO rules VALUES (3,'new-rule','acme-*',10,1,'org',0,3,0)", (3, 3)),
    ("UPDATE rules SET input_token_cost=8 WHERE id=1", (8, 8)),
    ("UPDATE rules SET match_pattern='nomatch-*' WHERE id=1", (2, 2)),
    ("UPDATE rules SET match_priority=-2 WHERE id=1", (2, 2)),
    ("UPDATE rules SET user_model_id='acme-v1', match_pattern='' WHERE id=1", (1, 2)),
    ("UPDATE rules SET deleted=1 WHERE id=1", (2, 2)),
    ("DELETE FROM rules", (0, 0)),  # admin bulk delete, no API callback
])
def test_worker_reads_only_committed_rules(tmp_path, mutation, want):
    # Independent database connections and a reader-local cache. The writer
    # notifies nobody: an admin or another process can commit these changes.
    path = tmp_path / "rules.sqlite3"
    with sqlite3.connect(path) as writer, sqlite3.connect(path) as reader:
        writer.execute("CREATE TABLE rules (id, user_model_id, match_pattern, match_priority, "
                       "created_at, organization_id, deleted, input_token_cost, output_token_cost)")
        reader.row_factory = sqlite3.Row

        class ReaderManager:
            def filter(self, *, organization_id):
                records = reader.execute("SELECT * FROM rules WHERE organization_id=? AND NOT deleted", (organization_id,))
                return Rows(SimpleNamespace(**record) for record in records)

        ns = otel_namespace([])
        ns["CustomAIModel"].objects = ReaderManager()
        def prices(org="org"):
            return tuple(ns["calculate_cost_from_tokens"](1_000_000, 0, m, org) for m in ("acme-v1", "acme-v2"))

        assert prices() == (0, 0)  # Warm negative lookups before creation.
        writer.executemany("INSERT INTO rules VALUES (?,?,?,?,?,?,?,?,?)", [
            tuple(vars(r).values()) for r in (row(1), row(2, pattern="*", priority=-1))
        ])
        assert prices() == (0, 0)
        writer.commit()
        assert prices() == (1, 1)
        writer.execute(mutation)
        assert prices() == (1, 1)
        writer.rollback()
        assert prices() == (1, 1)
        writer.execute(mutation)
        writer.commit()
        assert prices() == want
        assert prices("other-org") == (0, 0)


@pytest.mark.parametrize("class_name,method", [
    ("CustomAIModelCreateView", "post"), ("CustomAIModelDetailsView", "post"),
    ("EditCustomModel", "patch"), ("DeleteCustomAIModelView", "delete"),
])
def test_successful_rule_mutation_does_not_depend_on_cache(class_name, method):
    from uuid import uuid4
    from rest_framework import serializers
    from rest_framework.response import Response
    from tfc.utils.general_methods import GeneralMethods
    from model_hub.tests.test_custom_model_price_validation import MODEL_ID

    # Execute the actual mutation and, if present, its production invalidator
    # under autocommit: an unavailable cache must not turn a saved rule into a 400.
    deps = dict(cache=Mock(), uuid4=uuid4, transaction=SimpleNamespace(on_commit=lambda cb: cb()))
    deps["cache"].set.side_effect = OSError("cache unavailable")
    path = ROOT / "futureagi/model_hub/views/custom_model.py"
    body = [n for n in ast.parse(path.read_text()).body if isinstance(n, ast.FunctionDef)
            and n.name == "_invalidate_custom_model_pricing"]
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), deps)

    class DeleteRequest(serializers.Serializer):
        ids = serializers.ListField(child=serializers.UUIDField())

    database, qs = Mock(), Mock()
    database.DoesNotExist = LookupError
    model = SimpleNamespace(id=MODEL_ID, organization_id="org", provider="openai", user_model_id="model", save=Mock())
    database.objects.create.return_value = qs.get.return_value = qs.filter.return_value.first.return_value = model
    qs.filter.return_value.exists.return_value = False
    handler = load_handler(class_name, method, **deps, CustomAIModel=database,
        CustomAIModelSerializer=Mock(return_value=SimpleNamespace(data={})), Response=Response,
        CustomAIModelDeleteRequestSerializer=DeleteRequest,
        _custom_ai_model_queryset=lambda req: qs, get_request_organization=lambda req: SimpleNamespace(id="org"),
        request_workspace=lambda req: "workspace", submitted_config_not_valid=lambda *a, **k: False,
        model_key_missing=lambda *a: False, _checked_config=lambda p, c: c,
        validate_model_working=lambda **kwargs: None, logger=Mock(), get_error_message=str,
        build_error_envelope=lambda message, **kwargs: {"message": message})
    data = {"input_token_cost": 8}
    args = ()
    if class_name == "CustomAIModelCreateView":
        data.update(model_name="my-model", model_provider="openai", config_json={"key": "test-placeholder"})
        write = database.objects.create
    elif class_name == "CustomAIModelDetailsView":
        args, write = (MODEL_ID,), model.save
    elif method == "patch":
        data["id"], write = MODEL_ID, model.save
    else:
        data, write = {"ids": [MODEL_ID]}, qs.filter.return_value.update
    req = SimpleNamespace(method=method.upper(), data=data, user="user")
    response = handler(SimpleNamespace(_gm=GeneralMethods(), request=req), req, *args)
    write.assert_called_once()
    assert response.status_code == 200, response.data


def test_star_matching_is_literal_and_handles_many_stars():
    matches = otel_namespace([])["_custom_price_pattern_matches"]
    assert not matches("*a" * 100 + "b", "a" * 10000)
    for pattern, model in [("*", ""), ("a**b", "ab"), ("a*b*c", "abbc"), ("x?*", "x?1"), ("[a]*", "[a]test")]:
        assert matches(pattern, model)
    assert not matches("a*a", "a")
    assert not matches("x?*", "xy1")
