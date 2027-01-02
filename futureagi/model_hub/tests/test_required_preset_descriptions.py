import pytest

from model_hub.management.commands.seed_system_evals import seed_evals
from model_hub.models.evals_metric import EvalTemplate
from model_hub.tests.test_function_params_surfaces import dataset_for_eval
from model_hub.utils.function_eval_params import normalize_function_params

__all__ = ["dataset_for_eval"]


@pytest.mark.django_db
def test_preset_descriptions_need_no_settings(auth_client, dataset_for_eval):
    seed_evals(force=True)
    dataset = dataset_for_eval[0]
    for name in (
        "word_count_in_range",
        "contains",
        "contains_any",
        "regex",
        "starts_with",
        "length_between",
        "sentence_count",
        "latency_check",
        "precision_score",
        "f_beta_score",
        "payment_policy_adherence",
    ):
        template = EvalTemplate.no_workspace_objects.get(owner="system", name=name)
        for path in (
            f"/model-hub/get-eval-config?eval_id={template.id}",
            f"/model-hub/develops/{dataset.id}/get_eval_structure/{template.id}/?eval_type=preset",
        ):
            response = auth_client.get(path)
            assert response.status_code == 200, name
        if name == "word_count_in_range":
            data = response.json()["result"]["eval"]
            assert data["function_params_schema"]["max_words"]["required"]
            assert data["params"]["max_words"] is None
            with pytest.raises(ValueError, match="is required"):
                normalize_function_params(template.config, {})
