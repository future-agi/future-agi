"""Schema transformations save on the declared schema and run on added rows."""

import json

import pytest

from model_hub.models.develop_dataset import Cell
from model_hub.services.dataset_transforms import apply_transforms
from model_hub.tests.test_dataset_schema import (
    add,
    declared,
    install,
    path,
    scopes,  # noqa: F401  (fixture)
    snapshot,
    upload,
)

TRIM = [{"column": "question", "kind": "trim_whitespace"}]


def save(client, tenant, transforms, **extra):
    body = {**declared("off"), **extra}
    if transforms is not None:
        body["transforms"] = transforms
    return client.put(path(tenant), body, format="json")


def values(tenant):
    return sorted(
        Cell.no_workspace_objects.filter(
            dataset=tenant["dataset"], column=tenant["column"]
        ).values_list("value", flat=True)
    )


class TestTransformFunctions:
    def test_trim_whitespace_on_text_and_message_content(self):
        t = [{"column": "c", "kind": "trim_whitespace"}]
        assert apply_transforms({"c": "  hi \n"}, t) == {"c": "hi"}
        out = apply_transforms({"c": '[{"role":"user","content":" a "}]'}, t)
        assert json.loads(out["c"]) == [{"role": "user", "content": "a"}]
        assert apply_transforms({"c": "hi"}, t) == {"c": "hi"}

    def test_remove_system_messages_keeps_the_wrapper(self):
        t = [{"column": "c", "kind": "remove_system_messages"}]
        value = {
            "messages": [
                {"role": "system", "content": "s"},
                {"role": "user", "content": "u"},
            ]
        }
        out = apply_transforms({"c": value}, t)
        assert out["c"] == {"messages": [{"role": "user", "content": "u"}]}

    def test_to_openai_messages_maps_roles_and_content(self):
        t = [{"column": "c", "kind": "to_openai_messages"}]
        out = apply_transforms({"c": [{"speaker": "Human", "text": "hi"}]}, t)
        assert out["c"] == [{"role": "user", "content": "hi"}]
        assert apply_transforms(out, t) == out

    def test_to_openai_tools_wraps_plain_tools_once(self):
        t = [{"column": "c", "kind": "to_openai_tools"}]
        out = apply_transforms(
            {"c": [{"name": "f", "input_schema": {"type": "object"}}]}, t
        )
        assert out["c"] == [
            {
                "type": "function",
                "function": {"name": "f", "parameters": {"type": "object"}},
            }
        ]
        assert apply_transforms(out, t) == out

    def test_drop_unknown_fields_uses_the_declared_properties(self):
        t = [{"column": "c", "kind": "drop_unknown_fields"}]
        out = apply_transforms(
            {"c": '{"a":1,"b":2}'}, t, {"c": {"properties": {"a": {}}}}
        )
        assert json.loads(out["c"]) == {"a": 1}
        assert apply_transforms({"c": '{"a":1,"b":2}'}, t) == {"c": '{"a":1,"b":2}'}

    def test_empty_absent_and_unreadable_cells_are_left_alone(self):
        t = [{"column": "c", "kind": "remove_system_messages"}]
        assert apply_transforms({"c": ""}, t) == {"c": ""}
        assert apply_transforms({"c": None}, t) == {"c": None}
        assert apply_transforms({"c": "{not json"}, t) == {"c": "{not json"}
        assert apply_transforms({"d": "x"}, t) == {"d": "x"}


@pytest.mark.django_db
class TestSchemaTransformsApi:
    def test_transforms_save_read_back_and_survive_a_save_that_omits_them(self, scopes):  # noqa: F811
        a, _, ca, _ = scopes
        install(a, "off")
        response = save(ca, a, TRIM)
        assert response.status_code == 200, response.content
        assert response.json()["result"]["transforms"] == TRIM
        assert ca.get(path(a)).json()["result"]["transforms"] == TRIM
        a["dataset"].refresh_from_db()
        assert a["dataset"].dataset_config["schema"]["transforms"] == TRIM
        assert save(ca, a, None, enforce="check").status_code == 200
        assert ca.get(path(a)).json()["result"]["transforms"] == TRIM
        assert save(ca, a, []).status_code == 200
        assert "transforms" not in ca.get(path(a)).json()["result"]

    @pytest.mark.parametrize(
        "bad",
        [
            [{"column": "q", "kind": "shell"}],
            [{"column": "", "kind": "trim_whitespace"}],
            [{"column": "q", "kind": "trim_whitespace", "extra": 1}],
            [{"column": "q", "kind": "trim_whitespace"}] * 2,
            "trim_whitespace",
            [{"column": f"q{i}", "kind": "trim_whitespace"} for i in range(201)],
        ],
    )
    def test_bad_transforms_are_refused_without_saving(self, scopes, bad):  # noqa: F811
        a, _, ca, _ = scopes
        install(a, "off")
        before = snapshot(a)
        assert save(ca, a, bad).status_code == 400
        assert snapshot(a) == before

    def test_another_workspace_cannot_save_or_read_them(self, scopes):  # noqa: F811
        a, b, ca, cb = scopes
        install(a, "off")
        assert save(ca, a, TRIM).status_code == 200
        before = snapshot(a)
        assert save(cb, a, []).status_code in (403, 404)
        assert cb.get(path(a)).status_code in (403, 404)
        assert snapshot(a) == before

    def test_added_rows_are_transformed_before_they_are_stored(self, scopes):  # noqa: F811
        a, _, ca, _ = scopes
        install(a, "off")
        assert save(ca, a, TRIM).status_code == 200
        response = add(ca, a, ["  padded  "])
        assert response.status_code == 200, response.content
        assert "padded" in values(a)
        assert "  padded  " not in values(a)

    def test_the_schema_check_sees_the_transformed_value(self, scopes):  # noqa: F811
        a, _, ca, _ = scopes
        install(a, "reject")
        assert add(ca, a, [" allowed "]).status_code == 400
        assert save(ca, a, TRIM, enforce="reject").status_code == 200
        assert add(ca, a, [" allowed "]).status_code == 200
        assert "allowed" in values(a)

    def test_a_row_the_transform_cannot_repair_is_still_refused_whole(self, scopes):  # noqa: F811
        a, _, ca, _ = scopes
        install(a, "reject")
        assert save(ca, a, TRIM, enforce="reject").status_code == 200
        before = snapshot(a)
        assert add(ca, a, ["allowed", " invalid "]).status_code == 400
        assert snapshot(a) == before

    def test_imported_rows_are_transformed_and_checked(self, scopes):  # noqa: F811
        a, _, ca, _ = scopes
        install(a, "reject")
        assert (
            save(
                ca,
                a,
                [{"column": "question", "kind": "to_openai_messages"}],
                enforce="reject",
            ).status_code
            == 200
        )
        # "allowed" is not message data, so the transform leaves it and it passes.
        assert upload(ca, a, "question\nallowed\n").status_code == 200
        assert values(a).count("allowed") == 1

    def test_import_applies_a_message_transform_to_json_text(self, scopes):  # noqa: F811
        a, _, ca, _ = scopes
        install(a, "off")
        t = [{"column": "question", "kind": "remove_system_messages"}]
        assert save(ca, a, t).status_code == 200
        cell = json.dumps(
            [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        )
        csv = 'question\n"' + cell.replace('"', '""') + '"\n'
        assert upload(ca, a, csv).status_code == 200
        stored = [v for v in values(a) if v.startswith("[")]
        assert [json.loads(v) for v in stored] == [[{"role": "user", "content": "u"}]]

    def test_a_dataset_without_transforms_writes_exactly_as_before(self, scopes):  # noqa: F811
        a, _, ca, _ = scopes
        install(a, "off")
        assert add(ca, a, ["  keep  "]).status_code == 200
        assert "  keep  " in values(a)
