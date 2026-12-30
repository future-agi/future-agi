"""Requests that give prompts the same name at the same time: one of them gets it."""

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.db import close_old_connections, connection, transaction

from conftest import WorkspaceAwareAPIClient
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.serializers import prompt_template as prompt_serializers

URL = "/model-hub/prompt-templates/"
CONFIG = {
    "messages": [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}],
    "configuration": {"model": "gpt-4o-mini"},
}

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        connection.vendor != "postgresql", reason="advisory locks are PostgreSQL's"
    ),
]


@pytest.fixture
def at_once(auth_client, user, workspace, monkeypatch):
    """Send the POST or PATCH requests at the same moment, each on its own thread.

    Every name check is followed by a pause, so without a lock all the requests
    finish their check before the first prompt is written.
    """
    name_taken = prompt_serializers.prompt_name_taken

    def slow_name_taken(*args, **kwargs):
        taken = name_taken(*args, **kwargs)
        time.sleep(0.3)
        return taken

    monkeypatch.setattr(prompt_serializers, "prompt_name_taken", slow_name_taken)

    def send_all(requests):
        barrier = Barrier(len(requests))

        def send(request):
            method, path, body = request
            close_old_connections()
            client = WorkspaceAwareAPIClient()
            client.force_authenticate(user=user)
            client.set_workspace(workspace)
            try:
                barrier.wait(timeout=30)
                return getattr(client, method)(f"{URL}{path}", body, format="json")
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=len(requests)) as pool:
            return list(pool.map(send, requests))

    return send_all


def _create(name):
    return ("post", "", {"name": name})


def _create_draft(name):
    return ("post", "create-draft/", {"name": name, "prompt_config": [CONFIG]})


def _prompts(name):
    return PromptTemplate.no_workspace_objects.filter(name=name)


@pytest.mark.parametrize(
    "requests",
    [
        pytest.param([_create("same")] * 2, id="create"),
        pytest.param([_create_draft("same")] * 2, id="create-draft"),
        pytest.param([_create("same"), _create_draft("  same ")], id="one-of-each"),
        pytest.param([_create("same"), _create_draft("same")] * 3, id="six"),
    ],
)
def test_one_simultaneous_create_of_a_name_succeeds(auth_client, at_once, requests):
    responses = at_once(requests)

    made = [r for r in responses if r.status_code in (200, 201)]
    refused = [r for r in responses if r.status_code == 400]
    assert (len(made), len(refused)) == (1, len(requests) - 1)
    assert {r.json()["code"] for r in refused} == {"TEMPLATE_ALREADY_EXIST"}
    assert _prompts("same").count() == 1
    PromptVersion.no_workspace_objects.get_or_create(
        original_template=_prompts("same").get(),
        template_version="v1",
        defaults={"prompt_config_snapshot": CONFIG},
    )
    found = auth_client.get(f"{URL}get-template-by-name/", {"name": "same"})
    assert found.status_code == 200, found.content


@pytest.mark.parametrize("endpoint", ["save-name", "patch", "run_template"])
def test_one_simultaneous_rename_to_a_name_succeeds(
    at_once, organization, workspace, user, endpoint
):
    requests = []
    for number in range(2):
        prompt = PromptTemplate.no_workspace_objects.create(
            name=f"old-{number}",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        PromptVersion.no_workspace_objects.create(
            original_template=prompt,
            template_version="v1",
            is_draft=True,
            prompt_config_snapshot=CONFIG,
            variable_names={},
        )
        requests.append(
            {
                "save-name": ("post", f"{prompt.id}/save-name/", {"name": "new"}),
                "patch": ("patch", f"{prompt.id}/", {"name": "new"}),
                "run_template": (
                    "post",
                    f"{prompt.id}/run_template/",
                    {"name": "new", "prompt_config": [CONFIG]},
                ),
            }[endpoint]
        )

    responses = at_once(requests)

    assert sorted(r.status_code for r in responses) == [200, 400]
    refused = next(r for r in responses if r.status_code == 400)
    assert refused.json()["code"] == "TEMPLATE_ALREADY_EXIST"
    assert _prompts("new").count() == 1


def test_simultaneous_drafts_without_a_name_get_different_ones(at_once):
    responses = at_once([_create_draft("")] * 3)

    assert [r.status_code for r in responses] == [200] * 3
    assert {r.json()["result"]["name"] for r in responses} == {
        "Untitled-1",
        "Untitled-2",
        "Untitled-3",
    }


def test_different_names_do_not_wait_for_each_other(organization):
    """A write that must not wait is told that a name is held, and only that one."""

    def try_lock(name):
        close_old_connections()
        try:
            with transaction.atomic():
                return prompt_serializers.lock_prompt_name(
                    organization, name, wait=False
                )
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            assert prompt_serializers.lock_prompt_name(organization, "held")
            assert pool.submit(try_lock, "held").result(timeout=30) is False
            assert pool.submit(try_lock, "other").result(timeout=30) is True
        assert pool.submit(try_lock, "held").result(timeout=30) is True
