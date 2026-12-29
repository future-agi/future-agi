"""Template format of experiment prompts (issue #2661).

LLM experiments lock their messages from a prompt version, and the experiment
form does not send configuration.template_format for them. The runner and the
eval prompt_chain read the format from the resolved experiment prompt config,
so the resolver falls back to the format the version was saved with (after
its ownership check). A prompt saved without a format, and a version from
before experiments read the saved format, render with the renderer's default:
Jinja, a list cell as its JSON text. Experiment cell values are inserted as
written, never HTML-escaped.
"""

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from django.db import DEFAULT_DB_ALIAS

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import DatasetSourceChoices, ModelTypes
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentsTable,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services.experiment_config_resolver import (
    SAVED_FORMAT_MIGRATION,
    prompt_settings_changed,
    resolve_prompt_config,
    snapshot_template_format,
)
from model_hub.views import eval_runner
from model_hub.views.eval_runner import _resolve_special_value
from model_hub.views.experiment_runner import _render_native_messages
from model_hub.views.run_prompt import (
    _MUSTACHE_NOT_FOUND,
    TemplateRenderError,
    UnresolvedPromptPlaceholdersError,
    _mustache_lookup,
    populate_placeholders,
    render_template,
)
from tfc.utils import upgrade_time

JINJA_TEXT = "Hi {% if flag %}{{ name }}{% endif %}!"
MUSTACHE_TEXT = "Hi {{#flag}}{{name}}{{/flag}}!"
JSON_CELL = '{"q": "a < b & c"}'
# What the LLM experiment form sends as configuration.
LLM_FORM_CONFIGURATION = {"toolChoice": "auto", "tools": []}
UPGRADED_AT = datetime(2026, 1, 2, tzinfo=UTC)
# Prompt text and what a prompt without a format sends for the fixture row.
JINJA_CASES = [
    ("Hi {{name}}", "Hi Karthik"),
    ("Describe {{order.lines[0].sku}}", "Describe A1"),
    ("{{ name | upper }}", "KARTHIK"),
    ("{{ name | default('you') }}", "Karthik"),
    ("{% if flag %}Notes: {{flag}}{% endif %}", "Notes: yes"),
    ("Tags: {{tags}}", 'Tags: ["a", "b"]'),
]


def _snapshot(text, template_format=None):
    configuration = {"model": "gpt-4o"}
    if template_format is not None:
        configuration["template_format"] = template_format
    return {
        "messages": [{"role": "user", "content": [{"type": "text", "text": text}]}],
        "configuration": configuration,
        "placeholders": [],
    }


@pytest.fixture
def dataset_row(db, organization, user, workspace):
    dataset = Dataset.objects.create(
        name="template-format",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        column_order=[],
        column_config={},
    )
    columns = {
        name: Column.objects.create(
            name=name, data_type="text", dataset=dataset, source="OTHERS"
        )
        for name in ("name", "flag", "ctx", "order", "tags")
    }
    dataset.column_order = [str(c.id) for c in columns.values()]
    dataset.save()
    row = Row.objects.create(dataset=dataset, order=0)
    values = {
        "name": "Karthik",
        "flag": "yes",
        "ctx": JSON_CELL,
        "order": '{"lines": [{"sku": "A1"}], "grid": [[1, 2], [3]]}',
        "tags": '["a", "b"]',
    }
    for name, column in columns.items():
        Cell.objects.create(dataset=dataset, column=column, row=row, value=values[name])
    return dataset, row


@pytest.fixture
def upgraded(monkeypatch):
    """This install was upgraded at UPGRADED_AT."""
    monkeypatch.setattr(
        upgrade_time,
        "_applied",
        {(DEFAULT_DB_ALIAS, *SAVED_FORMAT_MIGRATION): UPGRADED_AT},
    )


@pytest.fixture
def make_epc(dataset_row, organization, workspace):
    """An experiment prompt config on the fixture dataset.

    The experiment records stay unsaved: the resolver only follows them to
    the dataset for its ownership check.
    """
    dataset, _ = dataset_row

    def make(
        text=None,
        template_format=None,
        configuration=None,
        messages=None,
        as_list=False,
        version_org=None,
        version_workspace=None,
        earlier=False,
    ):
        template = version = None
        if text is not None:
            template = PromptTemplate.objects.create(
                name="template-format prompt",
                organization=version_org or organization,
                workspace=version_workspace or workspace,
            )
            snapshot = _snapshot(text, template_format)
            version = PromptVersion.objects.create(
                original_template=template,
                template_version="v1",
                is_default=True,
                is_draft=False,
                prompt_config_snapshot=[snapshot] if as_list else snapshot,
            )
            if earlier:
                PromptVersion.objects.filter(pk=version.pk).update(
                    created_at=UPGRADED_AT - timedelta(days=1)
                )
                version.refresh_from_db()
        experiment = ExperimentsTable(name="exp", dataset=dataset)
        edt = ExperimentDatasetTable(name="exp-edt", experiment=experiment)
        return ExperimentPromptConfig(
            experiment_dataset=edt,
            name="exp",
            model="gpt-4o",
            prompt_template=template,
            prompt_version=version,
            configuration=dict(configuration or {}),
            messages=messages,
        )

    return make


def _resolved_format(epc):
    return resolve_prompt_config(epc)["configuration"].get("template_format")


@pytest.mark.django_db
class TestResolvePromptConfigTemplateFormat:
    def test_llm_form_payload_uses_version_saved_as_jinja(self, make_epc):
        epc = make_epc(JINJA_TEXT, "jinja", LLM_FORM_CONFIGURATION)
        configuration = resolve_prompt_config(epc)["configuration"]
        assert configuration["template_format"] == "jinja"
        assert configuration["tool_choice"] == "auto"

    def test_version_saved_as_mustache(self, make_epc):
        epc = make_epc(MUSTACHE_TEXT, "mustache", LLM_FORM_CONFIGURATION)
        assert _resolved_format(epc) == "mustache"

    def test_list_snapshot_is_read(self, make_epc):
        epc = make_epc(JINJA_TEXT, "jinja", as_list=True)
        assert _resolved_format(epc) == "jinja"

    def test_explicit_experiment_format_wins_over_version(self, make_epc):
        epc = make_epc(JINJA_TEXT, "jinja", {"template_format": "mustache"})
        assert _resolved_format(epc) == "mustache"

    def test_no_format_anywhere_stays_without_one(self, make_epc):
        epc = make_epc(JINJA_TEXT, None, LLM_FORM_CONFIGURATION)
        assert "template_format" not in resolve_prompt_config(epc)["configuration"]

    @pytest.mark.parametrize("saved_format", ["mustache", "jinja"])
    def test_earlier_version_has_no_format(self, make_epc, upgraded, saved_format):
        epc = make_epc(JINJA_TEXT, saved_format, earlier=True)
        assert "template_format" not in resolve_prompt_config(epc)["configuration"]

    def test_explicit_experiment_format_wins_over_earlier_version(
        self, make_epc, upgraded
    ):
        epc = make_epc(
            MUSTACHE_TEXT, "jinja", {"template_format": "mustache"}, earlier=True
        )
        assert _resolved_format(epc) == "mustache"

    def test_inline_messages_keep_their_own_format(self, make_epc):
        assert (
            _resolved_format(
                make_epc(configuration={"template_format": "jinja"}, messages=[])
            )
            == "jinja"
        )
        assert _resolved_format(make_epc(messages=[])) is None

    def test_stored_configuration_is_not_mutated(self, make_epc):
        epc = make_epc(JINJA_TEXT, "jinja", LLM_FORM_CONFIGURATION)
        resolve_prompt_config(epc)
        assert epc.configuration == LLM_FORM_CONFIGURATION

    def test_version_from_another_organization_is_not_read(self, make_epc):
        other_org = Organization.objects.create(name="Other template-format org")
        other_ws = Workspace.objects.create(
            name="Other WS", organization=other_org, is_default=True
        )
        epc = make_epc(
            JINJA_TEXT, "jinja", version_org=other_org, version_workspace=other_ws
        )
        with pytest.raises(ValueError):
            resolve_prompt_config(epc)

    def test_unchanged_editor_echo_is_not_a_settings_change(self, make_epc):
        # The worker stores the resolved format on the config; an editor that
        # sends the original request without it is the same run.
        epc = make_epc(JINJA_TEXT, "jinja", LLM_FORM_CONFIGURATION)
        stored = resolve_prompt_config(epc)
        epc.configuration = stored["configuration"]
        assert not prompt_settings_changed(
            epc, epc.model_config, epc.model_params, LLM_FORM_CONFIGURATION
        )


class TestSnapshotTemplateFormat:
    def test_reads_dict_and_list_snapshots(self):
        assert snapshot_template_format(_snapshot("x", "jinja")) == "jinja"
        assert snapshot_template_format([_snapshot("x", "mustache")]) == "mustache"

    def test_missing_or_malformed_is_none(self):
        assert snapshot_template_format(_snapshot("x")) is None
        assert snapshot_template_format([]) is None
        assert snapshot_template_format(None) is None
        assert snapshot_template_format({"configuration": "jinja"}) is None


def _render_like_experiment_run(epc, dataset_row):
    """Mirror the prompt activity and the experiment runner's render call."""
    dataset, row = dataset_row
    config = resolve_prompt_config(epc)
    messages = config["messages"]
    if isinstance(messages, dict) and "messages" in messages:
        messages = messages["messages"]
    model_config = config.get("configuration", {})
    out = populate_placeholders(
        messages,
        dataset.id,
        row.id,
        None,
        model_name="gpt-4o",
        template_format=model_config.get("template_format"),
        escape_mustache=False,
    )
    return "".join(seg.get("text", "") for seg in out[0]["content"])


def _prompt_chain(epc, dataset_row):
    dataset, row = dataset_row
    runner = SimpleNamespace(
        experiment_dataset=SimpleNamespace(id="edt", prompt_config=epc),
        dataset=dataset,
        column=None,
    )
    return _resolve_special_value("prompt_chain", row, runner)


def _agent_prompt_chain(node_snapshot, dataset_row):
    """prompt_chain for an agent experiment whose LLM node has this snapshot."""
    dataset, row = dataset_row
    runner = SimpleNamespace(
        experiment_dataset=SimpleNamespace(
            id="edt", prompt_config=None, agent_config=object()
        ),
        dataset=dataset,
        column=None,
    )
    with mock.patch.object(
        eval_runner, "_get_agent_node_messages", return_value=node_snapshot
    ):
        return _resolve_special_value("prompt_chain", row, runner)


@pytest.mark.django_db
class TestExperimentRendersInSavedFormat:
    def test_jinja_saved_prompt_renders_as_jinja(self, make_epc, dataset_row):
        epc = make_epc(JINJA_TEXT, "jinja", LLM_FORM_CONFIGURATION)
        assert _render_like_experiment_run(epc, dataset_row) == "Hi Karthik!"

    def test_mustache_saved_prompt_renders_as_mustache(self, make_epc, dataset_row):
        epc = make_epc(MUSTACHE_TEXT, "mustache", LLM_FORM_CONFIGURATION)
        assert _render_like_experiment_run(epc, dataset_row) == "Hi Karthik!"

    @pytest.mark.parametrize("text,expected", JINJA_CASES)
    @pytest.mark.parametrize("saved_format", ["mustache", "jinja", None])
    def test_earlier_version_keeps_its_rendering(
        self, make_epc, dataset_row, upgraded, saved_format, text, expected
    ):
        """In a new experiment, in a rerun of an old one, and in prompt_chain."""
        epc = make_epc(text, saved_format, LLM_FORM_CONFIGURATION, earlier=True)
        assert _render_like_experiment_run(epc, dataset_row) == expected
        # The worker stores the resolved settings; a rerun starts from them.
        epc.configuration = resolve_prompt_config(epc)["configuration"]
        assert _render_like_experiment_run(epc, dataset_row) == expected
        assert _prompt_chain(epc, dataset_row) == f"user: {expected}"

    @pytest.mark.parametrize("text,expected", JINJA_CASES)
    def test_prompt_saved_without_a_format_renders_as_jinja(
        self, make_epc, dataset_row, upgraded, text, expected
    ):
        """A version saved through the API, and inline messages."""
        version = make_epc(text, None, LLM_FORM_CONFIGURATION)
        assert _render_like_experiment_run(version, dataset_row) == expected
        messages = [{"role": "user", "content": [{"type": "text", "text": text}]}]
        inline = make_epc(messages=messages)
        assert _render_like_experiment_run(inline, dataset_row) == expected

    def test_new_mustache_version_reads_list_paths(
        self, make_epc, dataset_row, upgraded
    ):
        text = "{{#flag}}{{order.lines[0].sku}} {{order.grid[1][0]}}{{/flag}}"
        epc = make_epc(text, "mustache", LLM_FORM_CONFIGURATION)
        assert _render_like_experiment_run(epc, dataset_row) == "A1 3"
        epc = make_epc("{{order.lines[0].sku}}", "mustache", LLM_FORM_CONFIGURATION)
        assert _render_like_experiment_run(epc, dataset_row) == "A1"
        assert _prompt_chain(epc, dataset_row) == "user: A1"

    @pytest.mark.parametrize(
        "path",
        [
            "order.lines[7].sku",
            "order.lines[0].sku[0]",
            "order.missing[0]",
            "order[0]",
            "name[0]",
        ],
    )
    def test_mustache_list_path_without_a_value_renders_empty(
        self, make_epc, dataset_row, upgraded, path
    ):
        # In Mustache, a placeholder without a value (including an out-of-range
        # list index) renders as empty text; strict=True still refuses it.
        epc = make_epc("{{" + path + "}}", "mustache", LLM_FORM_CONFIGURATION)
        assert _render_like_experiment_run(epc, dataset_row) == ""

    @pytest.mark.parametrize(
        "name,expected",
        [
            ("lines[0]", "A1"),
            ("grid[0][1]", "2"),
            ("grid[1][0]", "3"),
            # A name that contains brackets is read as it is written first.
            ("cell[3]", "literal"),
            ("cell[3][0]", None),
            ("list[4][1]", None),
            ("lines[1]", None),
            ("lines[0][0]", None),
            ("lines[x]", None),
            ("lines[-1]", None),
            ("lines[]", None),
            ("lines[\u0661]", None),
            ("lines[0000000000]", None),
            ("[0]", None),
            ("lines0]", None),
            ("deep" + "[0]" * 32, "bottom"),
            ("deep" + "[0]" * 33, None),
        ],
    )
    def test_mustache_reads_an_indexed_name(self, name, expected):
        deep = "bottom"
        for _ in range(32):
            deep = [deep]
        values = {
            "lines": ["A1"],
            "grid": [["1", "2"], ["3"]],
            "cell[3]": "literal",
            "list[4]": ["first", "second"],
            "deep": deep,
        }
        found = _mustache_lookup(name, [values])
        assert found == (_MUSTACHE_NOT_FOUND if expected is None else expected)

    @pytest.mark.parametrize(
        "name",
        ["a" + "[1]" * 34_000 + "x", "a" + "[1]" * 34_000, "a" + "[1" * 50_000 + "]"],
        ids=["indexes-then-text", "indexes", "open-brackets"],
    )
    def test_a_very_long_name_is_refused_at_once(self, name):
        started = time.monotonic()
        with pytest.raises(TemplateRenderError):
            render_template(
                "{{" + name + "}}", {"q": 1}, template_format="mustache", strict=True
            )
        assert time.monotonic() - started < 2

    def test_mustache_saved_prompt_sends_cell_values_raw(self, make_epc, dataset_row):
        epc = make_epc("In: {{ctx}}", "mustache", LLM_FORM_CONFIGURATION)
        assert _render_like_experiment_run(epc, dataset_row) == f"In: {JSON_CELL}"

    def test_inline_mustache_config_sends_cell_values_raw(self, make_epc, dataset_row):
        # TTS / image experiment cards save inline messages.
        messages = [{"role": "user", "content": [{"type": "text", "text": "{{ctx}}"}]}]
        epc = make_epc(configuration={"template_format": "mustache"}, messages=messages)
        assert _render_like_experiment_run(epc, dataset_row) == JSON_CELL

    def test_eval_prompt_chain_uses_saved_jinja_format(self, make_epc, dataset_row):
        epc = make_epc(JINJA_TEXT, "jinja", LLM_FORM_CONFIGURATION)
        assert _prompt_chain(epc, dataset_row) == "user: Hi Karthik!"

    def test_eval_prompt_chain_keeps_mustache_cell_values_raw(
        self, make_epc, dataset_row
    ):
        epc = make_epc("In: {{ctx}}", "mustache", LLM_FORM_CONFIGURATION)
        assert _prompt_chain(epc, dataset_row) == f"user: In: {JSON_CELL}"

    def test_eval_prompt_chain_skips_a_version_it_cannot_read(
        self, make_epc, dataset_row
    ):
        other_org = Organization.objects.create(name="Other prompt_chain org")
        other_ws = Workspace.objects.create(
            name="Other WS", organization=other_org, is_default=True
        )
        epc = make_epc(
            JINJA_TEXT, "jinja", version_org=other_org, version_workspace=other_ws
        )
        assert _prompt_chain(epc, dataset_row) is None

    def test_agent_prompt_chain_uses_node_saved_jinja_format(self, dataset_row):
        # The agent runtime renders a Jinja-saved LLM node with Jinja.
        snapshot = _snapshot(JINJA_TEXT, "jinja")
        assert _agent_prompt_chain(snapshot, dataset_row) == "user: Hi Karthik!"

    def test_agent_prompt_chain_node_without_format_uses_default(self, dataset_row):
        snapshot = _snapshot(MUSTACHE_TEXT)
        assert _agent_prompt_chain(snapshot, dataset_row) == "user: Hi Karthik!"

    def test_agent_prompt_chain_keeps_mustache_cell_values_raw(self, dataset_row):
        snapshot = _snapshot("In: {{ctx}}", "mustache")
        assert _agent_prompt_chain(snapshot, dataset_row) == f"user: In: {JSON_CELL}"

    def test_run_prompt_explicit_mustache_still_escapes(self, dataset_row):
        dataset, row = dataset_row
        messages = [{"role": "user", "content": "In: {{ctx}}"}]
        out = populate_placeholders(
            messages, dataset.id, row.id, None, "gpt-4o", template_format="mustache"
        )
        assert out[0]["content"][0]["text"] == (
            "In: {&quot;q&quot;: &quot;a &lt; b &amp; c&quot;}"
        )


@pytest.mark.django_db
class TestExperimentsFromBeforeTheUpgrade:
    """They render with Jinja whatever format the version was saved in, with list
    cells as their JSON text, and run with the settings they stored, without
    their version's tools and settings. As in every experiment, a row without a
    value for a placeholder is not sent."""

    BEFORE = datetime(2020, 1, 1, tzinfo=UTC)
    TOOLS = [{"name": "lookup", "config": {"function": {"name": "lookup"}}}]
    # The old form saved limits in camelCase, which no run read.
    OLD_PARAMS = {"temperature": 0.5, "maxTokens": 50, "topP": None}

    @pytest.fixture
    def make_old_epc(self, make_epc):
        def make(*args, **kwargs):
            epc = make_epc(*args, **kwargs)
            epc.experiment_dataset.created_at = self.BEFORE
            if epc.prompt_version:
                epc.prompt_version.created_at = self.BEFORE
            return epc

        return make

    def _with_version_settings(self, epc):
        """The version has tools and settings, the variant the old form's."""
        epc.prompt_version.prompt_config_snapshot["configuration"].update(
            tools=self.TOOLS,
            temperature=0.9,
            max_tokens=100,
            response_format="json_object",
        )
        epc.model_params = dict(self.OLD_PARAMS)
        return epc

    def test_the_migration_that_tells_them_apart_exists(self):
        app, name = SAVED_FORMAT_MIGRATION
        root = Path(__file__).resolve().parents[2]
        assert (root / app / "migrations" / f"{name}.py").is_file()

    @pytest.mark.parametrize("saved_format", ["mustache", "jinja", None])
    def test_it_renders_with_jinja_again(self, make_old_epc, dataset_row, saved_format):
        epc = make_old_epc(JINJA_TEXT, saved_format, LLM_FORM_CONFIGURATION)
        assert _resolved_format(epc) is None
        assert _render_like_experiment_run(epc, dataset_row) == "Hi Karthik!"
        assert _prompt_chain(epc, dataset_row) == "user: Hi Karthik!"

    def test_a_list_cell_stays_json_text(self, make_old_epc, dataset_row):
        dataset, row = dataset_row
        Cell.objects.filter(dataset=dataset, row=row, column__name="ctx").update(
            value='["a", "b"]'
        )
        epc = make_old_epc("In: {{ctx}}", "jinja", LLM_FORM_CONFIGURATION)
        assert _render_like_experiment_run(epc, dataset_row) == 'In: ["a", "b"]'

    @pytest.mark.parametrize(
        "text,saved_format", [(MUSTACHE_TEXT, "mustache"), (JINJA_TEXT, "jinja")]
    )
    def test_a_version_saved_after_the_upgrade_uses_its_format(
        self, make_old_epc, dataset_row, text, saved_format
    ):
        # Editing an experiment to use a new version keeps the variant's record.
        epc = make_old_epc(text, saved_format, LLM_FORM_CONFIGURATION)
        epc.prompt_version.created_at = datetime.now(UTC)
        assert _resolved_format(epc) == saved_format
        assert _render_like_experiment_run(epc, dataset_row) == "Hi Karthik!"

    def test_inline_prompts_converted_after_the_upgrade_keep_their_rendering(
        self, make_old_epc, dataset_row
    ):
        # The conversion saves the old prompt in a new version without a format.
        epc = self._with_version_settings(
            make_old_epc(JINJA_TEXT, None, LLM_FORM_CONFIGURATION)
        )
        epc.prompt_version.created_at = datetime.now(UTC)
        resolved = resolve_prompt_config(epc)
        assert resolved["configuration"] == LLM_FORM_CONFIGURATION
        assert resolved["model_params"] == self.OLD_PARAMS
        assert _render_like_experiment_run(epc, dataset_row) == "Hi Karthik!"

    def test_its_own_format_is_used(self, make_old_epc):
        epc = make_old_epc(MUSTACHE_TEXT, None, {"template_format": "mustache"})
        assert _resolved_format(epc) == "mustache"

    def test_an_inline_prompt_keeps_its_stored_settings(self, make_old_epc):
        epc = make_old_epc(messages=[], configuration=LLM_FORM_CONFIGURATION)
        epc.model_params = dict(self.OLD_PARAMS)
        resolved = resolve_prompt_config(epc)
        assert resolved["configuration"] == LLM_FORM_CONFIGURATION
        assert resolved["model_params"] == self.OLD_PARAMS

    @pytest.mark.parametrize("new_part", ["variant", "version"])
    def test_a_new_variant_or_version_uses_the_version_settings(
        self, make_old_epc, new_part
    ):
        epc = self._with_version_settings(
            make_old_epc(JINJA_TEXT, "jinja", LLM_FORM_CONFIGURATION)
        )
        record = {"variant": epc.experiment_dataset, "version": epc.prompt_version}
        record[new_part].created_at = datetime.now(UTC)
        resolved = resolve_prompt_config(epc)
        assert resolved["configuration"]["tools"] == self.TOOLS
        assert resolved["model_params"] == {
            "temperature": 0.5,
            "max_tokens": 50,
            "response_format": "json_object",
        }

    def test_saving_it_unchanged_is_not_a_settings_change(self, make_old_epc):
        # The editor sends snake_case names and leaves nulls out.
        epc = self._with_version_settings(
            make_old_epc(JINJA_TEXT, "jinja", LLM_FORM_CONFIGURATION)
        )
        sent = {"temperature": 0.5, "max_tokens": 50}
        configuration = {"tools": [], "tool_choice": "auto"}
        assert not prompt_settings_changed(epc, {}, sent, configuration)
        assert prompt_settings_changed(
            epc, {}, {**sent, "max_tokens": 60}, configuration
        )
        assert prompt_settings_changed(
            epc, {}, sent, {**configuration, "tools": self.TOOLS}
        )

    def test_a_new_variant_on_an_earlier_version_keeps_its_rendering(
        self, make_old_epc, dataset_row
    ):
        """It uses the version's tools and settings, and the text renders as
        experiments always rendered that version."""
        epc = self._with_version_settings(
            make_old_epc(JINJA_TEXT, "mustache", LLM_FORM_CONFIGURATION)
        )
        epc.experiment_dataset.created_at = datetime.now(UTC)
        epc.model_params = {}
        resolved = resolve_prompt_config(epc)
        assert "template_format" not in resolved["configuration"]
        assert resolved["configuration"]["tools"] == self.TOOLS
        assert resolved["model_params"] == {
            "temperature": 0.9,
            "max_tokens": 100,
            "response_format": "json_object",
        }
        assert _render_like_experiment_run(epc, dataset_row) == "Hi Karthik!"
        assert _prompt_chain(epc, dataset_row) == "user: Hi Karthik!"

    def test_a_rerun_sends_and_keeps_what_the_experiment_stored(
        self, make_old_epc, dataset_row, user, monkeypatch
    ):
        from tfc.temporal.experiments import activities

        dataset, _ = dataset_row
        epc = self._with_version_settings(
            make_old_epc(JINJA_TEXT, "mustache", LLM_FORM_CONFIGURATION)
        )
        epc.prompt_version.save()
        experiment = ExperimentsTable.objects.create(
            name="exp", dataset=dataset, snapshot_dataset=dataset, user=user
        )
        variant = ExperimentDatasetTable.objects.create(
            name="exp-edt", experiment=experiment
        )
        epc.experiment_dataset = variant
        epc.save()
        for record in (variant, epc.prompt_version):
            type(record).objects.filter(pk=record.pk).update(created_at=self.BEFORE)
        monkeypatch.setattr(activities, "close_old_connections", lambda: None)

        setup = activities._setup_prompt_v2_sync(
            experiment_id=str(experiment.id),
            dataset_id=str(dataset.id),
            experiment_prompt_config_id=str(epc.id),
        )

        assert setup["model_config"] == LLM_FORM_CONFIGURATION
        assert setup["run_prompt_config"] == self.OLD_PARAMS
        stored = ExperimentPromptConfig.objects.get(pk=epc.pk)
        assert stored.configuration == LLM_FORM_CONFIGURATION
        assert stored.model_params == self.OLD_PARAMS


class TestNativePromptRows:
    """Native runs render pinned row inputs through _render_native_messages."""

    COLUMNS = [
        {
            "source_id": "src-ctx",
            "snapshot_id": "snap-ctx",
            "name": "ctx",
            "data_type": "text",
        }
    ]

    def _render(self, text, template_format):
        out = _render_native_messages(
            [{"role": "user", "content": text}],
            {"src-ctx": JSON_CELL},
            self.COLUMNS,
            "gpt-4o",
            template_format,
        )
        return out[0]["content"][0]["text"]

    def test_mustache_cell_value_is_sent_raw(self):
        assert self._render("In: {{ctx}}", "mustache") == f"In: {JSON_CELL}"

    def test_jinja_cell_value_is_sent_raw(self):
        assert self._render("In: {{ ctx }}", "jinja") == f"In: {JSON_CELL}"

    def test_a_prompt_without_a_format_renders_as_jinja(self):
        assert self._render("{% if ctx %}{{ ctx.q }}{% endif %}", None) == "a < b & c"
