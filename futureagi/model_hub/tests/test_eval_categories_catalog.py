"""The categories of the Evaluations page: what each finds, its count, its catalog.

EVAL_CATEGORY_TAGS is the one list behind the filter, the counts and (as
EVAL_TAGS) the chips on the page.
"""

import re
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from model_hub.management.commands.seed_system_evals import (
    SYSTEM_EVALS_VERSION,
    _yaml_to_template_fields,
    load_yaml_evals,
    seed_evals,
)
from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.tests.recorded_experiments import make_dataset
from model_hub.utils.eval_list import (
    EVAL_CATEGORY_TAGS,
    _tag_spellings,
    build_user_eval_list_items,
    count_eval_categories,
    has_any_tag,
    with_any_tag,
)
from simulate.services import harness_evals

URL = "/model-hub/eval-templates/list/"
CONSTANT_JS = (
    Path(__file__).resolve().parents[3]
    / "frontend"
    / "src"
    / "sections"
    / "evals"
    / "constant.js"
)
MUSTACHE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")

NEW_EVALS = {
    368: "logical_consistency",
    369: "step_by_step_reasoning",
    370: "mathematical_reasoning_accuracy",
    371: "causal_reasoning_validity",
    372: "multi_hop_reasoning",
    373: "clinical_accuracy",
    374: "medical_citation_grounding",
    375: "phi_hipaa_compliance",
    376: "medication_safety_check",
    377: "financial_calculation_accuracy",
    378: "regulatory_disclosure_compliance",
    379: "fiduciary_advice_boundary",
    380: "financial_data_hallucination",
    381: "sales_objection_handling",
    382: "discovery_question_quality",
    383: "value_proposition_clarity",
    384: "pricing_accuracy_compliance",
}
DOMAIN_TAG = {
    **dict.fromkeys(range(368, 373), "Reasoning"),
    **dict.fromkeys(range(373, 377), "Medical"),
    **dict.fromkeys(range(377, 381), "Finance"),
    **dict.fromkeys(range(381, 385), "Sales"),
}
# Not listed on purpose. The string checks need a keyword, a length or a pattern
# that the pages have no field for; the rest are replaced or internal.
HIDDEN = {
    "answer_similarity",
    "api_call",
    "contains",
    "contains_all",
    "contains_any",
    "contains_none",
    "content_moderation",
    "content_safety_violation",
    "custom_code_evaluation",
    "deterministic_evals",
    "ends_with",
    "equals",
    "factual_accuracy",
    "is_compliant",
    "is_factually_consistent",
    "json_scheme_validation",
    "length_between",
    "length_greater_than",
    "length_less_than",
    "prompt_adherence",
    "protect_flash",
    "recall_score",
    "regex",
    "starts_with",
}


@pytest.fixture(scope="module")
def catalog() -> list[dict[str, Any]]:
    return load_yaml_evals()


@pytest.fixture
def make_eval(organization, workspace):
    def make(name: str, tags: list[str], **fields: Any) -> EvalTemplate:
        return EvalTemplate.no_workspace_objects.create(
            **{
                "name": name,
                "organization": organization,
                "workspace": workspace,
                "owner": OwnerChoices.USER.value,
                "eval_type": "llm",
                "config": {"output": "score"},
                "eval_tags": tags,
                "visible_ui": True,
                **fields,
            }
        )

    return make


@pytest.fixture
def listed(auth_client):
    def ask(**body: Any) -> dict[str, Any]:
        response = auth_client.post(URL, body, format="json")
        assert response.status_code == 200, response.content
        return response.json()["result"]

    return ask


def _above_zero(counts: dict[str, int]) -> dict[str, int]:
    assert list(counts) == list(EVAL_CATEGORY_TAGS)
    return {category: count for category, count in counts.items() if count}


# --- The list -------------------------------------------------------------------


def test_the_page_has_the_same_categories():
    entries = re.findall(
        r'value: "([A-Z_]+)",\s*label: "[^"]+",\s*icon: "[^"]+",\s*'
        r"aliases: \[([^\]]*)\]",
        CONSTANT_JS.read_text(encoding="utf-8"),
    )
    shown = {value: tuple(re.findall(r'"([^"]+)"', tags)) for value, tags in entries}
    assert shown == EVAL_CATEGORY_TAGS
    assert list(shown) == list(EVAL_CATEGORY_TAGS)


def test_no_tag_is_in_two_categories():
    tags = Counter(tag.lower() for tags in EVAL_CATEGORY_TAGS.values() for tag in tags)
    assert len(EVAL_CATEGORY_TAGS) == 17
    assert [tag for tag, uses in tags.items() if uses > 1] == []


@pytest.mark.parametrize(
    "asked", ["SECURITY_RED_TEAMING", "security_red_teaming", "Security Red Teaming"]
)
def test_a_category_stands_for_every_tag_it_covers(asked):
    assert _tag_spellings([asked]) == [
        "adversarial",
        "red teaming",
        "red_teaming",
        "security",
        "security red teaming",
        "security_red_teaming",
    ]


def test_an_older_tag_stands_only_for_itself():
    assert _tag_spellings(["RED_TEAMING"]) == ["red teaming", "red_teaming"]
    assert _tag_spellings(["Voice"]) == ["voice"]
    assert _tag_spellings(["refunds"]) == ["refunds"]


@pytest.mark.django_db
def test_with_any_tag_finds_every_spelling_of_a_category(make_eval, organization):
    for name, tag in (
        ("built_in", "Red Teaming"),
        ("created", "red_teaming"),
        ("security", "SECURITY"),
        ("adversarial", "adversarial"),
        ("picked", "SECURITY_RED_TEAMING"),
        ("other", "Safety"),
    ):
        make_eval(name, [tag])
    mine = EvalTemplate.no_workspace_objects.filter(organization=organization)

    def names(*tags: str) -> set[str]:
        return set(with_any_tag(mine, tags).values_list("name", flat=True))

    everything = {"built_in", "created", "security", "adversarial", "picked"}
    assert names("SECURITY_RED_TEAMING") == everything
    assert names("SECURITY_RED_TEAMING", "SAFETY") == {*everything, "other"}
    assert names("RED_TEAMING") == {"built_in", "created"}


def test_has_any_tag_reads_tags_as_the_query_does():
    assert has_any_tag(["Red Teaming"], ["SECURITY_RED_TEAMING"])
    assert has_any_tag(["red_teaming", "refunds"], ["RED_TEAMING"])
    assert not has_any_tag(["Security"], ["RED_TEAMING"])
    assert not has_any_tag(None, ["RED_TEAMING"])


@pytest.mark.django_db
def test_the_evaluation_drawer_filters_by_category(
    make_eval, auth_client, organization, workspace, user
):
    """The drawer's Use Cases buttons send `use_cases` to get_evals_list."""
    dataset = make_dataset(organization, workspace, user, rows=())
    for name, tag in (
        ("built_in", "Red Teaming"),
        ("created", "red_teaming"),
        ("security", "Security"),
        ("other", "Safety"),
    ):
        make_eval(name, [tag])

    def names(*use_cases: str) -> set[str]:
        response = auth_client.get(
            f"/model-hub/develops/{dataset.id}/get_evals_list/",
            {"eval_categories": "user_built", "use_cases": use_cases},
        )
        assert response.status_code == 200, response.content
        return {item["name"] for item in response.json()["result"]["evals"]}

    assert names("SECURITY_RED_TEAMING") == {"built_in", "created", "security"}
    assert names("RED_TEAMING") == {"built_in", "created"}


# --- The counts -----------------------------------------------------------------


def test_an_evaluator_counts_once_in_a_category():
    counts = count_eval_categories(
        [
            ["Voice", "Audio", "Latency"],
            ["VOICE_AUDIO", "voice"],
            ["agents", "Tool Use", "red_teaming"],
            ["refunds"],
            [],
            None,
        ]
    )
    assert _above_zero(counts) == {
        "AGENTS_TOOLS": 1,
        "SECURITY_RED_TEAMING": 1,
        "VOICE_AUDIO": 2,
    }


@pytest.mark.django_db
def test_the_list_counts_each_category(make_eval, listed):
    make_eval("call_one", ["Voice", "Audio"])
    make_eval("call_two", ["audio", "Sales"], eval_type="code")
    make_eval("chat_one", ["Conversation"])
    make_eval("call_draft", ["Voice"], visible_ui=False)

    def counts(**body: Any) -> dict[str, int]:
        return _above_zero(listed(owner_filter="user", **body)["category_counts"])

    everything = {"CONVERSATION": 1, "VOICE_AUDIO": 2, "SALES": 1}
    assert counts() == everything
    # A picked category narrows the list, not the counts beside it.
    picked = listed(owner_filter="user", filters={"tags": ["SALES"]})
    assert picked["total"] == 1
    assert _above_zero(picked["category_counts"]) == everything
    # Every other filter narrows both, and so does the search; a page does not.
    assert counts(search="call one") == {"VOICE_AUDIO": 1}
    assert counts(filters={"eval_type": ["code"], "tags": ["CONVERSATION"]}) == {
        "VOICE_AUDIO": 1,
        "SALES": 1,
    }
    assert counts(page_size=1, page=1) == everything


@pytest.mark.django_db
def test_the_owner_filter_narrows_the_counts(make_eval, listed):
    before = listed(owner_filter="system")["category_counts"]
    make_eval("mine", ["Simulation"])
    make_eval(
        "built_in_one",
        ["Simulation"],
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=None,
    )

    system = listed(owner_filter="system")["category_counts"]
    assert system["SIMULATION"] == before["SIMULATION"] + 1
    everyone = listed(owner_filter="all")["category_counts"]
    assert everyone["SIMULATION"] == system["SIMULATION"] + 1


@pytest.mark.django_db
def test_each_count_is_the_total_that_category_lists(listed):
    seed_evals(force=True)
    counts = listed(owner_filter="system")["category_counts"]
    totals = {
        category: listed(owner_filter="system", filters={"tags": [category]})["total"]
        for category in EVAL_CATEGORY_TAGS
    }
    assert counts == totals
    assert min(counts.values()) >= 5


# --- The catalog ----------------------------------------------------------------


def test_every_listed_eval_is_in_a_category_and_none_is_thin(catalog):
    tags = {
        entry["name"]: _yaml_to_template_fields(entry)["eval_tags"]
        for entry in catalog
        if entry.get("visible_ui", True)
    }
    nowhere = [
        name
        for name, carried in tags.items()
        if not any(count_eval_categories([carried]).values())
    ]
    assert nowhere == []
    counts = count_eval_categories(tags.values())
    assert {name: count for name, count in counts.items() if count < 5} == {}


def test_only_the_intended_evals_are_hidden(catalog):
    hidden = {entry["name"] for entry in catalog if not entry.get("visible_ui", True)}
    assert hidden == HIDDEN


def test_ids_and_names_are_unique(catalog):
    for field in ("eval_id", "name"):
        uses = Counter(entry[field] for entry in catalog)
        assert [value for value, count in uses.items() if count > 1] == []


def test_a_seeded_database_picks_the_new_evals_up():
    assert SYSTEM_EVALS_VERSION >= 62


@pytest.mark.parametrize("eval_id", sorted(NEW_EVALS))
def test_a_new_judge_is_complete(catalog, eval_id):
    entry = next(e for e in catalog if e["eval_id"] == eval_id)
    config = entry["config"]
    assert entry["name"] == NEW_EVALS[eval_id]
    assert entry["_track"] == "agent"
    assert entry["visible_ui"] is True
    assert entry["eval_tags"][0] == DOMAIN_TAG[eval_id]
    assert entry["criteria"] == config["rule_prompt"]

    required = set(config["required_keys"])
    assert set(MUSTACHE.findall(config["rule_prompt"])) == required
    assert set(config.get("optional_keys") or []) < required
    assert set(config["config_params_desc"]) == required
    assert set(config["param_modalities"]) == required

    fields = _yaml_to_template_fields(entry)
    if config["output"] == "Pass/Fail":
        assert entry["choices"] == ["Passed", "Failed"]
        assert fields["output_type_normalized"] == "pass_fail"
    else:
        assert config["output"] == "score"
        assert fields["output_type_normalized"] == "percentage"


@pytest.mark.django_db
def test_attached_hidden_builtin_eval_is_listed_on_dataset(
    make_eval, auth_client, organization, workspace, user
):
    """Hidden built-ins (e.g. equals) stay out of pickers, but once attached to
    a dataset they must appear in get_evals_list?eval_type=user so SDK/CLI runs
    can identify them."""
    dataset = make_dataset(organization, workspace, user, rows=())
    hidden_builtin = make_eval(
        "equals",
        ["Output Validation"],
        owner=OwnerChoices.SYSTEM.value,
        eval_type="code",
        visible_ui=False,
    )
    attached = UserEvalMetric.objects.create(
        name="equals",
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        template=hidden_builtin,
        config={"mapping": {}},
        status=StatusType.COMPLETED.value,
    )

    items = build_user_eval_list_items([attached])
    assert [str(item["id"]) for item in items] == [str(attached.id)]

    response = auth_client.get(
        f"/model-hub/develops/{dataset.id}/get_evals_list/",
        {"eval_type": "user"},
    )
    assert response.status_code == 200, response.content
    assert any(
        str(item["id"]) == str(attached.id)
        for item in response.json()["result"]["evals"]
    )

    picker = auth_client.get(f"/model-hub/develops/{dataset.id}/get_evals_list/")
    assert picker.status_code == 200, picker.content
    assert all(item["name"] != "equals" for item in picker.json()["result"]["evals"])


# --- Environments ---------------------------------------------------------------


@pytest.mark.parametrize(
    "tag, voice, text",
    [
        ("AGENTS_TOOLS", True, True),
        ("CONVERSATION", True, True),
        ("VOICE_AUDIO", True, False),
        ("SALES", False, False),
    ],
)
def test_a_custom_eval_tagged_by_category_is_offered_like_its_tags(tag, voice, text):
    template = EvalTemplate(name="mine", eval_tags=[tag])
    assert harness_evals._has_relevant_tag(template, "voice") is voice
    assert harness_evals._has_relevant_tag(template, "text") is text
