"""Create and update of custom code evals store static params from the code.

Only a parameter with an int/float/bool/str literal default (other than
input/output/expected) becomes a ``function_params_schema`` entry. Every other
named parameter stays a mapping row, and ``required_keys`` stays empty.
"""

import pytest

from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

pytestmark = pytest.mark.django_db

_CREATE_V2_URL = "/model-hub/eval-templates/create-v2/"

DEFAULT_TEMPLATE_CODE = (
    "def evaluate(input, output, expected, context, **kwargs):\n"
    "    if expected is None:\n"
    "        return None\n"
    "    return output == expected\n"
)


def _update_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/update/"


def _create_code_eval(auth_client, name, code, language="python"):
    response = auth_client.post(
        _CREATE_V2_URL,
        {
            "name": name,
            "eval_type": "code",
            "instructions": "",
            "code": code,
            "code_language": language,
            "model": "turing_large",
            "output_type": "pass_fail",
            "is_draft": False,
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    return EvalTemplate.objects.get(id=response.data["result"]["id"])


def test_create_custom_named_inputs_stay_row_inputs(auth_client):
    template = _create_code_eval(
        auth_client,
        "custom-names-eval",
        "def evaluate(question, answer, **kwargs):\n    return True\n",
    )
    assert template.config["required_keys"] == []
    assert "function_params_schema" not in template.config


def test_create_default_template_keeps_empty_required_keys(auth_client):
    template = _create_code_eval(
        auth_client, "default-code-eval", DEFAULT_TEMPLATE_CODE
    )
    assert template.config["required_keys"] == []
    assert "function_params_schema" not in template.config


def test_create_literal_default_becomes_static_param(auth_client):
    template = _create_code_eval(
        auth_client,
        "max-words-eval",
        "def evaluate(output, reference, max_words_length=100, **kwargs):\n"
        "    return len(output.split()) <= max_words_length\n",
    )
    assert template.config["required_keys"] == []
    assert template.config["function_params_schema"] == {
        "max_words_length": {"type": "integer", "default": 100}
    }


def test_create_javascript_literal_default_becomes_static_param(auth_client):
    template = _create_code_eval(
        auth_client,
        "js-threshold-eval",
        "function evaluate({ output, threshold = 0.5, ...kwargs }) {\n"
        "  return { score: 1 };\n"
        "}\n",
        language="javascript",
    )
    assert template.config["function_params_schema"] == {
        "threshold": {"type": "number", "default": 0.5}
    }


def test_update_rederives_and_keeps_stored_schema_when_unparseable(auth_client):
    template = _create_code_eval(
        auth_client,
        "update-code-eval",
        "def evaluate(output, max_words_length=100):\n    return True\n",
    )

    response = auth_client.put(
        _update_url(template.id),
        {"code": "def evaluate(output, limit=5, strict=False):\n    return True\n"},
        format="json",
    )
    assert response.status_code == 200, response.data
    template.refresh_from_db()
    assert template.config["required_keys"] == []
    assert template.config["function_params_schema"] == {
        "limit": {"type": "integer", "default": 5},
        "strict": {"type": "boolean", "default": False},
    }

    # Code with no parseable evaluate(...) keeps the stored schema.
    response = auth_client.put(
        _update_url(template.id),
        {"code": "def evaluate(output, limit=5:\n    return True\n"},
        format="json",
    )
    assert response.status_code == 200, response.data
    template.refresh_from_db()
    assert template.config["function_params_schema"] == {
        "limit": {"type": "integer", "default": 5},
        "strict": {"type": "boolean", "default": False},
    }

    # All params are row inputs again: nothing static left to store.
    response = auth_client.put(
        _update_url(template.id),
        {"code": "def evaluate(question, answer):\n    return True\n"},
        format="json",
    )
    assert response.status_code == 200, response.data
    template.refresh_from_db()
    assert template.config["required_keys"] == []
    assert "function_params_schema" not in template.config


@pytest.mark.parametrize("blank", ["", "  \n"])
@pytest.mark.parametrize("extra", [{}, {"is_draft": True}, {"publish": True}])
def test_update_never_erases_the_code_of_an_eval_in_use(auth_client, blank, extra):
    code = "function evaluate({ output }) {\n  return { score: 1 };\n}\n"
    template = _create_code_eval(
        auth_client, "keep-code-eval", code, language="javascript"
    )
    versions = EvalTemplateVersion.objects.filter(eval_template_id=template.id)
    before = list(versions.values_list("id", "is_default"))

    # What the prompt workbench sent when only the name or threshold changed.
    response = auth_client.put(
        _update_url(template.id),
        {
            "code": blank,
            "code_language": "python",
            "pass_threshold": 0.9,
            **extra,
        },
        format="json",
    )

    assert response.status_code == 400
    assert "Code is required" in str(response.data)
    template.refresh_from_db()
    assert template.config["code"] == code
    assert template.config["language"] == "javascript"
    assert template.criteria == code
    assert template.pass_threshold != 0.9
    assert list(versions.values_list("id", "is_default")) == before


def test_update_lets_an_unpublished_draft_hold_no_code_while_it_is_written(
    auth_client,
):
    created = auth_client.post(
        _CREATE_V2_URL,
        {
            "name": "",
            "eval_type": "code",
            "instructions": "",
            "code": DEFAULT_TEMPLATE_CODE,
            "code_language": "python",
            "model": "turing_large",
            "output_type": "pass_fail",
            "is_draft": True,
        },
        format="json",
    )
    assert created.status_code == 200, created.data
    template_id = created.data["result"]["id"]

    response = auth_client.put(
        _update_url(template_id),
        {"eval_type": "code", "code": "", "is_draft": True},
        format="json",
    )

    assert response.status_code == 200, response.data
    template = EvalTemplate.objects.get(id=template_id)
    assert template.visible_ui is False
    assert template.config["code"] == ""
