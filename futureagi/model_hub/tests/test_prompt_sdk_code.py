"""The code shown for a prompt runs as it is, and ``?version=`` works."""

import ast
import json
import re
import subprocess

import pytest

from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.serializers.prompt_requests import PromptRunRequestSerializer

pytestmark = pytest.mark.django_db

URL = "/model-hub/prompt-templates/"
# Text that breaks each language's quoting when it is pasted in unescaped.
TEXT = 'It\'s "quoted" {{topic}} \\ `tick`\nnext ✓'


@pytest.fixture
def prompt(organization, workspace, user):
    template = PromptTemplate.no_workspace_objects.create(
        name='Bob\'s "reply"',
        organization=organization,
        workspace=workspace,
        created_by=user,
        variable_names={"topic": ["tea"]},
    )
    for number, model in ((1, "gpt-4o-mini"), (2, "gpt-4o")):
        PromptVersion.no_workspace_objects.create(
            original_template=template,
            template_version=f"v{number}",
            is_default=number == 2,
            is_draft=False,
            prompt_config_snapshot={
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": TEXT}]}
                ],
                "configuration": {"model": model, "stream": True, "top_p": None},
            },
            variable_names={"topic": [f"only-v{number}"]},
            evaluation_configs={},
        )
    return template


def _code(client, prompt, language, **query):
    response = client.get(f"{URL}{prompt.id}/get-sdk-code/{language}/", query)
    assert response.status_code == 200, response.content
    return response.json()["result"][language]


def _body(language, code):
    """The request body a snippet sends."""
    if language == "curl":
        # Let a shell read it, with a curl that prints its arguments.
        script = "curl() { printf '%s\\0' \"$@\"; }\n" + code
        output = subprocess.run(
            ["sh", "-c", script], capture_output=True, check=True, text=True
        ).stdout
        words = output.split("\0")
        return json.loads(words[words.index("--data") + 1])
    if language in ("python", "langchain"):
        for node in ast.parse(code).body:
            if isinstance(node, ast.Assign) and node.targets[0].id == "data":
                return ast.literal_eval(node.value)
    if language == "go":
        # A Go string literal with these escapes reads like a JSON string.
        literal = re.search(r'\[\]byte\((".*")\)\n', code)[1]
        return json.loads(json.loads(literal))
    start = code.index("const data = ") + len("const data = ")
    return json.JSONDecoder().raw_decode(code[start:])[0]


@pytest.mark.parametrize(
    "language", ["python", "typescript", "curl", "langchain", "nodejs", "go"]
)
def test_snippet_sends_a_body_the_run_endpoint_accepts(auth_client, prompt, language):
    code = _code(auth_client, prompt, language)

    body = _body(language, code)

    assert body["name"] == prompt.name
    assert body["is_run"] is True
    assert body["evaluation_configs"] == []
    assert body["variable_names"] == {"topic": ["tea"]}
    (config,) = body["prompt_config"]
    assert config["messages"][0]["content"][0]["text"] == TEXT
    assert config["configuration"]["model"] == "gpt-4o"
    serializer = PromptRunRequestSerializer(data=body)
    assert serializer.is_valid(), serializer.errors
    if language in ("typescript", "curl", "nodejs"):
        assert "True" not in code and "None" not in code


@pytest.mark.parametrize("language", ["python", "typescript", "curl"])
def test_snippet_of_a_named_version(auth_client, prompt, language):
    body = _body(language, _code(auth_client, prompt, language, version="v1"))

    assert body["version"] == "v1"
    assert body["prompt_config"][0]["configuration"]["model"] == "gpt-4o-mini"
    assert body["variable_names"] == {"topic": ["only-v1"]}


def test_snippet_of_a_missing_version_or_prompt(auth_client, prompt):
    missing = auth_client.get(
        f"{URL}{prompt.id}/get-sdk-code/python/", {"version": "v9"}
    )
    assert missing.status_code == 400
    assert missing.json()["message"] == "Version not found."
    unknown = auth_client.get(
        f"{URL}00000000-0000-0000-0000-000000000000/get-sdk-code/python/"
    )
    assert unknown.status_code == 404


def test_prompt_list_filters_by_version(auth_client, prompt, organization, workspace):
    other = PromptTemplate.no_workspace_objects.create(
        name="only one", organization=organization, workspace=workspace
    )
    PromptVersion.no_workspace_objects.create(
        original_template=other, template_version="v1"
    )
    PromptVersion.no_workspace_objects.create(
        original_template=other, template_version="v2"
    ).delete()

    def names(version):
        response = auth_client.get(URL, {"version": version})
        assert response.status_code == 200, response.content
        return {row["name"] for row in response.json()["results"]}

    assert names("v1") == {prompt.name, "only one"}
    assert names("V2") == {prompt.name}
    assert names("v7") == set()
