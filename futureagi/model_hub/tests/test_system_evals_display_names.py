"""Verify all system eval YAMLs define readable display names and seed/list expose them."""

import pytest

from model_hub.management.commands.seed_system_evals import (
    _yaml_to_template_fields,
    load_yaml_evals,
    seed_evals,
)

pytestmark = pytest.mark.django_db


def test_every_system_eval_yaml_has_human_readable_display_name():
    evals = load_yaml_evals()
    assert len(evals) > 0
    visible = [e for e in evals if e.get("visible_ui", True)]
    assert len(visible) > 0

    for eval_def in evals:
        src_file = eval_def.get("_source_file")
        dname = eval_def.get("display_name")
        assert isinstance(dname, str) and dname.strip(), (
            f"Missing display_name in {src_file}"
        )
        assert "_" not in dname, (
            f"display_name must not be snake_case: {dname!r} in {src_file}"
        )
        fields = _yaml_to_template_fields(eval_def)
        assert fields["config"].get("display_name") == dname


def test_eval_template_list_returns_display_name_for_seeded_system_evals(auth_client):
    seed_evals(force=True)
    resp = auth_client.post(
        "/model-hub/eval-templates/list/",
        {"owner_filter": "system", "page": 0, "page_size": 25},
        format="json",
    )
    assert resp.status_code == 200, resp.content
    items = resp.json()["result"]["items"]
    assert len(items) > 0
    for item in items:
        item_name = item.get("name")
        assert item.get("display_name"), f"Missing display_name for {item_name}"
        assert "_" not in item["display_name"]
