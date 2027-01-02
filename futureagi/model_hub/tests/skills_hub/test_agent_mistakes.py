"""Calls a model gets wrong easily: each one says what to do instead."""

import pytest

from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.resolve import resolve
from model_hub.services.skills_hub.versions import publish_by_name
from model_hub.tests.skills_hub import test_runtime_api_http as runtime

pytestmark = pytest.mark.django_db
# The isolated ClickHouse of the runtime tests.
runtime_ch = runtime.runtime_ch
live_service = runtime.live_service
project = runtime.project


@pytest.fixture
def publish(organization, workspace, hub_actor, make_skill_files):
    def run(*, body="Read the request.", labels=()):
        return publish_by_name(
            organization=organization,
            workspace=workspace,
            actor=hub_actor,
            files=make_skill_files(body=body),
            note="",
            labels=list(labels),
            acknowledge_warnings=True,
        )

    return run


def test_a_missing_label_names_the_labels_there_are(publish, organization, workspace):
    def open_production():
        with pytest.raises(SkillsHubError) as missing:
            resolve(organization=organization, workspace=workspace, name="help-desk")
        assert (missing.value.code, missing.value.status) == ("label_not_found", 404)
        return missing.value.message

    publish()
    assert "no labels" in open_production() and "latest" in open_production()
    publish(body="Read it twice.", labels=["staging", "beta"])
    assert "production" in open_production()
    assert "the labels beta, staging" in open_production()


@pytest.mark.integration
@pytest.mark.parametrize("half", [{"agent": "worker"}, {"service": "support"}])
def test_half_an_agent_is_refused_for_agent_callers_only(
    half,
    user,
    organization,
    workspace,
    hub_skill,
    publish_skill,
    project,
    live_service,
):
    version = publish_skill(hub_skill).version
    runtime.seed_ch_spans(
        [runtime.load(project, version)],
        client=live_service,
        version_from_created_at=True,
    )

    def read(*, by_agent=True, **agent):
        query = runtime.params(
            hub_skill, project_id=str(project.pk), group_by="agent", **agent
        )
        return runtime.get(user, organization, workspace, query, by_agent=by_agent)

    whole = read(service="support", agent="worker")
    assert [row["loads"] for row in whole.data["result"]["rows"]] == [1]
    refused = read(**half)
    assert refused.status_code == 400, refused.data
    assert "service and agent together" in refused.data["message"]
    # The web app, REST and SDK callers get the answer they always got: the
    # missing one counts as empty.
    answered = read(by_agent=False, **half)
    assert answered.status_code == 200, answered.data
    assert answered.data["result"]["rows"] == []
