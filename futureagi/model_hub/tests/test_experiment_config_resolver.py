"""Template format of experiment prompts (issue #2661).

LLM experiments lock their messages from a prompt version, and the experiment
form does not send configuration.template_format for them. The runner and the
eval prompt_chain read the format from the resolved experiment prompt config,
so the resolver falls back to the format the version was saved with (after
its ownership check), or a Jinja prompt renders as Mustache. Experiment cell
values are inserted as written, never HTML-escaped.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import mock

import pytest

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
    experiment_template_format,
    prompt_settings_changed,
    resolve_prompt_config,
    snapshot_template_format,
)
from model_hub.views import eval_runner
from model_hub.views.eval_runner import _resolve_special_value
from model_hub.views.experiment_runner import _render_native_messages
from model_hub.views.run_prompt import populate_placeholders

JINJA_TEXT = "Hi {% if flag %}{{ name }}{% endif %}!"
MUSTACHE_TEXT = "Hi {{#flag}}{{name}}{{/flag}}!"
JSON_CELL = '{"q": "a < b & c"}'
# What the LLM experiment form sends as configuration.
LLM_FORM_CONFIGURATION = {"toolChoice": "auto", "tools": []}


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
        for name in ("name", "flag", "ctx")
    }
    dataset.column_order = [str(c.id) for c in columns.values()]
    dataset.save()
    row = Row.objects.create(dataset=dataset, order=0)
    values = {"name": "Karthik", "flag": "yes", "ctx": JSON_CELL}
    for name, column in columns.items():
        Cell.objects.create(dataset=dataset, column=column, row=row, value=values[name])
    return dataset, row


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

    def test_no_format_anywhere_uses_experiment_default(self, make_epc):
        epc = make_epc(MUSTACHE_TEXT, None, LLM_FORM_CONFIGURATION)
        assert _resolved_format(epc) == "mustache"

    def test_inline_messages_keep_their_own_format(self, make_epc):
        assert (
            _resolved_format(
                make_epc(configuration={"template_format": "jinja"}, messages=[])
            )
            == "jinja"
        )
        assert _resolved_format(make_epc(messages=[])) == "mustache"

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

    def test_version_without_format_renders_as_mustache(self, make_epc, dataset_row):
        # Versions saved before the format existed use the experiment default.
        epc = make_epc(MUSTACHE_TEXT, None, LLM_FORM_CONFIGURATION)
        assert _render_like_experiment_run(epc, dataset_row) == "Hi Karthik!"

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
    """They rendered with Jinja whatever format the version was saved in, and
    keep doing so on every run, with list cells as their JSON text. They also
    keep the settings they stored, without their version's tools and settings."""

    BEFORE = datetime(2020, 1, 1, tzinfo=UTC)

    @pytest.fixture
    def make_old_epc(self, make_epc):
        def make(*args, **kwargs):
            epc = make_epc(*args, **kwargs)
            epc.experiment_dataset.created_at = self.BEFORE
            if epc.prompt_version:
                epc.prompt_version.created_at = self.BEFORE
            return epc

        return make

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

    def test_the_settings_a_run_stores_do_not_change_the_next_run(self, make_old_epc):
        epc = make_old_epc(JINJA_TEXT, "mustache", LLM_FORM_CONFIGURATION)
        epc.configuration = resolve_prompt_config(epc)["configuration"]
        assert _resolved_format(epc) is None
        assert not prompt_settings_changed(
            epc, epc.model_config, epc.model_params, LLM_FORM_CONFIGURATION
        )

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

    def test_inline_prompts_converted_after_the_upgrade_keep_jinja(
        self, make_old_epc, dataset_row
    ):
        # The conversion saves the old prompt in a new version without a format.
        epc = make_old_epc(JINJA_TEXT, None, LLM_FORM_CONFIGURATION)
        epc.prompt_version.created_at = datetime.now(UTC)
        assert _resolved_format(epc) is None
        assert _render_like_experiment_run(epc, dataset_row) == "Hi Karthik!"

    def test_its_own_format_is_used(self, make_old_epc):
        epc = make_old_epc(MUSTACHE_TEXT, None, {"template_format": "mustache"})
        assert _resolved_format(epc) == "mustache"

    TOOLS = [{"name": "lookup", "config": {"function": {"name": "lookup"}}}]
    # The old form saved limits in camelCase, which no run read.
    OLD_PARAMS = {"temperature": 0.5, "maxTokens": 50, "topP": None}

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

    def test_a_rerun_uses_the_settings_the_first_run_used(self, make_old_epc):
        epc = self._with_version_settings(
            make_old_epc(JINJA_TEXT, "jinja", LLM_FORM_CONFIGURATION)
        )
        resolved = resolve_prompt_config(epc)
        # Equal to what is stored, so the worker does not rewrite the record.
        assert resolved["configuration"] == LLM_FORM_CONFIGURATION
        assert resolved["model_params"] == self.OLD_PARAMS
        assert resolved["model_config"] == {}

    def test_a_converted_inline_prompt_keeps_its_stored_settings(self, make_old_epc):
        # The conversion saves a new version without a format.
        epc = self._with_version_settings(
            make_old_epc(JINJA_TEXT, None, LLM_FORM_CONFIGURATION)
        )
        epc.prompt_version.created_at = datetime.now(UTC)
        resolved = resolve_prompt_config(epc)
        assert resolved["configuration"] == LLM_FORM_CONFIGURATION
        assert resolved["model_params"] == self.OLD_PARAMS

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

    def test_rows_dispatched_without_a_format(self):
        # Rows the previous version dispatched, and inline prompt configs.
        old = SimpleNamespace(created_at=self.BEFORE)
        new = SimpleNamespace(created_at=datetime.now(UTC))
        assert experiment_template_format({}, old) is None
        assert experiment_template_format({}, new) == "mustache"
        assert experiment_template_format({"template_format": "jinja"}, old) == "jinja"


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
