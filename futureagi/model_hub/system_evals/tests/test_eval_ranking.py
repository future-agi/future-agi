from pathlib import Path

import pytest
import yaml


def test_ranking_counts_irrelevant_documents_in_the_average():
    path = Path(__file__).parents[1] / "specialty" / "eval_ranking.yaml"
    template = yaml.safe_load(path.read_text())
    criteria = template["criteria"]
    assert criteria == template["config"]["rule_prompt"]
    assert (
        "Score 1.0 if documents comprehensively answer all subqueries" not in criteria
    )
    assert "sum(final_relevance) / number_of_documents" in criteria
    assert "[1, 0, 0]" in criteria and "0.3333" in criteria
    assert "{{input}}" in criteria and "{{context}}" in criteria


@pytest.mark.django_db
def test_ranking_seed_updates_an_installed_prompt_in_place():
    from django.core.cache import cache

    from model_hub.management.commands.seed_system_evals import seed_evals
    from model_hub.models.evals_metric import EvalTemplate

    previous = cache.get("system_evals_version")
    try:
        seed_evals(force=True)
        row = EvalTemplate.no_workspace_objects.get(owner="system", name="eval_ranking")
        expected = row.criteria
        row.criteria = "stale"
        row.config = {**row.config, "rule_prompt": "stale"}
        row.save(update_fields=["criteria", "config"])
        cache.set("system_evals_version", 65, timeout=None)
        seed_evals()
        row.refresh_from_db()
        assert row.criteria == row.config["rule_prompt"] == expected
        assert seed_evals() == (0, 0, 0)
    finally:
        if previous is None:
            cache.delete("system_evals_version")
        else:
            cache.set("system_evals_version", previous, timeout=None)
