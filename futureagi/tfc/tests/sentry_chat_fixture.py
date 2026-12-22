"""One claimed prompt chat, with in-memory substitutes for its external I/O."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import redis
import tiktoken
from django.db.models.expressions import RawSQL

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.run_prompt import PromptVersion
from simulate.models import CallExecution, ChatMessageModel, RunTest, Scenarios
from simulate.models.test_execution import TestExecution

_METADATA_MERGE_SQL = "COALESCE(call_metadata, '{}'::jsonb) || %s::jsonb"


def _evaluate_metadata_merge(current, expression):
    """The stored value a JSONB merge UPDATE leaves, as PostgreSQL computes it.

    Only the call metadata merge is understood; any other SQL fails the test.
    """
    sql, params = expression.sql, expression.params
    if sql != _METADATA_MERGE_SQL or len(params) != 1:
        pytest.fail(f"Unexpected CallExecution SQL update: {sql}")
    merged = dict(current) if isinstance(current, dict) else {}
    merged.update(json.loads(params[0]))
    return merged


def claimed_prompt_chat(monkeypatch):
    organization = Organization(name="Fixture org")
    run = RunTest(
        source_type="prompt",
        organization=organization,
        workspace=Workspace(organization=organization),
        prompt_version=PromptVersion(
            prompt_config_snapshot={
                "configuration": {"model": "gpt-4o-mini"},
                "messages": [{"role": "system", "content": "Answer briefly."}],
            },
        ),
    )
    call = CallExecution(
        status=CallExecution.CallStatus.ONGOING,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        scenario=Scenarios(name="Fixture scenario"),
        test_execution=TestExecution(
            run_test=run, status=TestExecution.ExecutionStatus.RUNNING
        ),
        call_metadata={"system_prompt": "Ask one question.", "initial_message": "Hi!"},
    )

    by_id = {str(call.id): call}
    query = SimpleNamespace(get=lambda *, id: by_id[id])
    monkeypatch.setattr(CallExecution.objects, "select_related", lambda *args: query)

    # Keep the stored row separate from the live call, including its mutable metadata.
    stored = {
        field: deepcopy(getattr(call, field))
        for field in (
            "assistant_id",
            "call_metadata",
            "simulation_call_type",
            "started_at",
            "status",
            "ended_reason",
            "ended_at",
            "completed_at",
        )
    }

    def save(*, update_fields=None):
        fields = stored.keys() if update_fields is None else update_fields
        stored.update({field: deepcopy(getattr(call, field)) for field in fields})

    def refresh_from_db():
        for field, value in stored.items():
            setattr(call, field, deepcopy(value))

    monkeypatch.setattr(call, "save", Mock(wraps=save))
    monkeypatch.setattr(call, "refresh_from_db", refresh_from_db)
    # Every conditional UPDATE on the call, in order: the lookups it filtered
    # on, the fields it set, and the rows it changed (0 or 1).
    updates = []
    call.row_updates = updates

    class CallRows:
        """This call's stored row, as a conditional UPDATE (the task's start
        claim, initiate_chat's writes fenced on it, and the failure writes
        fenced on the attempt's start) sees it. Any other query on
        CallExecution fails the test."""

        lookups = {
            "id",
            "status",
            "status__in",
            "started_at",
            "started_at__isnull",
            "completed_at",
        }

        def __init__(self, predicates):
            self.predicates = predicates

        def filter(self, *args, **kwargs):
            if args or not kwargs.keys() <= self.lookups:
                pytest.fail(f"Unexpected CallExecution filter: {args} {kwargs}")
            return CallRows([*self.predicates, *kwargs.items()])

        def exclude(self, *args, **kwargs):
            # Only the finished-status guard of a fenced failure write.
            if args or kwargs.keys() != {"status__in"}:
                pytest.fail(f"Unexpected CallExecution exclude: {args} {kwargs}")
            return CallRows(
                [*self.predicates, ("status__not_in", kwargs["status__in"])]
            )

        def matches(self):
            for key, value in self.predicates:
                if key == "id":
                    held = str(value) == str(call.id)
                elif key == "started_at__isnull":
                    held = (stored["started_at"] is None) == value
                elif key == "status__in":
                    held = stored["status"] in value
                elif key == "status__not_in":
                    held = stored["status"] not in value
                else:
                    held = stored[key] == value
                if not held:
                    return False
            return True

        def update(self, **fields):
            if "id" not in dict(self.predicates):
                pytest.fail(f"Unscoped CallExecution update: {self.predicates}")
            landed = self.matches()
            updates.append(
                SimpleNamespace(
                    lookups={key for key, _ in self.predicates},
                    fields=set(fields),
                    rows=int(landed),
                )
            )
            if not landed:
                return 0
            for field, value in fields.items():
                if isinstance(value, RawSQL):
                    value = _evaluate_metadata_merge(stored.get(field), value)
                stored[field] = deepcopy(value)
                setattr(call, field, deepcopy(value))
            return 1

    monkeypatch.setattr(
        CallExecution.objects, "filter", lambda *a, **kw: CallRows([]).filter(*a, **kw)
    )
    monkeypatch.setattr(CallExecution.objects, "get", lambda *, id: by_id[str(id)])
    messages = []

    def create_message(**fields):
        row = ChatMessageModel(**fields)
        messages.append(row)
        return row

    message_lookups = {
        "created_at__gte": lambda row, value: row.created_at >= value,
        "created_at__lte": lambda row, value: row.created_at <= value,
        "role": lambda row, value: row.role == value,
    }

    class MessageRows:
        """The call's stored messages, as the task's usage totals read them."""

        def __init__(self, rows):
            self.rows = rows

        def filter(self, *args, **kwargs):
            if args or not kwargs.keys() <= message_lookups.keys():
                pytest.fail(f"Unexpected ChatMessageModel filter: {args} {kwargs}")
            return MessageRows(
                [
                    row
                    for row in self.rows
                    if all(message_lookups[k](row, v) for k, v in kwargs.items())
                ]
            )

        def count(self):
            return len(self.rows)

        def order_by(self, *keys):
            # Ascending with NULLs last, as PostgreSQL orders them.
            def sort_key(row):
                return [(getattr(row, k) is None, getattr(row, k)) for k in keys]

            return sorted(self.rows, key=sort_key)

        def aggregate(self, **kwargs):
            return {name: sum(row.tokens or 0 for row in self.rows) for name in kwargs}

    def filter_messages(*, call_execution):
        return MessageRows(
            [m for m in messages if m.call_execution_id == call_execution.id]
        )

    monkeypatch.setattr(ChatMessageModel.objects, "create", create_message)
    monkeypatch.setattr(ChatMessageModel.objects, "filter", filter_messages)

    # The task imports lock/state helpers that PING at import time. Stub the
    # Redis command transport *before* loading the task, not its usage checks.
    cache = {
        f"plan:{organization.id}": "payg",
        f"billing_status:{organization.id}": "active",
    }

    def command(client, verb, *args, **kwargs):
        if verb == "PING":
            return True
        if verb == "GET":
            return cache.get(args[0])
        if verb == "PUBLISH":
            return 0
        pytest.fail(f"Unexpected Redis command: {verb}")

    monkeypatch.setattr(redis.Redis, "execute_command", command)
    # The token estimator otherwise downloads a vocabulary on a cold machine.
    encoding = SimpleNamespace(encode=str.split)
    monkeypatch.setattr(tiktoken, "get_encoding", lambda name: encoding)

    # Keep prompt assembly, model selection and response handling real. The
    # catalog sees no custom rows and one synthetic workspace credential.
    no_custom_models = CustomAIModel.objects.none()
    monkeypatch.setattr(CustomAIModel.objects, "get_queryset", lambda: no_custom_models)
    # The scoped custom-model lookup reads through the unscoped manager.
    monkeypatch.setattr(
        CustomAIModel.no_workspace_objects, "get_queryset", lambda: no_custom_models
    )
    # Shaped like a saved ApiKey row, including the provider it was saved for.
    key = SimpleNamespace(provider="openai", key="fixture", actual_key="fixture")

    def workspace_key(*, organization_id, workspace_id, provider, **scope):
        assert organization_id == str(organization.id)
        assert workspace_id == str(run.workspace_id) and provider == "openai"
        # The key must also belong to an active workspace of this organization.
        assert scope == {
            "workspace__organization_id": str(organization.id),
            "workspace__is_active": True,
            "workspace__deleted": False,
        }
        rows = SimpleNamespace(first=lambda: key)
        rows.order_by = lambda *fields: rows
        return rows

    monkeypatch.setattr(ApiKey.objects, "filter", workspace_key)

    import litellm

    def model_reply(*, messages, model, **kwargs):
        assert messages[-1] == {"role": "user", "content": "Hi!"}
        return litellm.ModelResponse(
            model=model,
            choices=[{"message": {"role": "assistant", "content": "How can I help?"}}],
            usage={"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        )

    monkeypatch.setattr(litellm, "completion", model_reply)
    return call
