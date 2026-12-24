"""Fix my agent on a run with too few failing cases: the fix's first step has the builder
write variations of each into a suite version private to the fix, keeps those the base
version fails, and leaves the environment's suite, drafts and dataset as they were."""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import OperationalError
from django.test import TestCase
from django.utils import timezone

from model_hub.models.develop_dataset import Row
from simulate.models import (
    AgentFixRun,
    CallExecution,
    HarnessEnvironmentVersion,
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HostedHarnessConversationEvent,
    HostedHarnessConversationLease,
    HostedHarnessConversationMessage,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.harness_versioning import HashKind, VersionOrigin, VersionStatus
from simulate.pydantic_schemas.agent_fix import (
    CheckRunRequest,
    FixRequest,
    FixStep,
    Surface,
)
from simulate.selectors.agent_fix import (
    VARIATIONS_LABEL,
    engine_brief,
    fix_deadline,
    inventory,
    preload_variations_progress,
    variations_blocker,
    variations_minutes,
    variations_progress,
)
from simulate.services import agent_fix_runs
from simulate.services import agent_fix_variations as variations
from simulate.services.agent_fix_agents import agent_kind
from simulate.services.agent_fix_engine import start_check_run
from simulate.services.agent_fix_runs import (
    close_fix_run,
    launch_fix_run,
    retry_fix_run,
)
from simulate.services.agent_fix_sweep import sweep_lost_fix_runs
from simulate.services.harness_versioning import archives, drafts
from simulate.services.harness_versioning.read import list_versions
from simulate.services.harness_versioning.versions import move_default
from simulate.services.hosted_harness import (
    HostedHarnessError,
    VersionPicks,
    create_selected_harness_run,
)
from simulate.services.hosted_harness_conversation import (
    promote_conversation_checkpoint,
    publish_conversation_workspace,
)
from simulate.temporal.types.agent_fix import VariationsStep
from simulate.tests.harness_validation import prove_pair
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixture
    KEYS,
    _locked_version,
    _move_default_suite,
    _receipts,
    _run,
    temporal,
)
from simulate.tests.test_harness_agent_versions import _environment
from simulate.tests.test_harness_amend_archive import NAMES
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_drafts import _lease
from simulate.tests.test_harness_versioning_record import _authoring, _scenario
from simulate.tests.test_hosted_harness_conversation import (
    _put_conversation_checkpoint,
)

pytestmark = pytest.mark.django_db

PARENT = KEYS[0]
# The failing case and its three variations just reach it.
FLOOR = 4


@pytest.fixture(autouse=True)
def floor(settings):
    settings.AGENT_FIX_MIN_FAILING_CASES = FLOOR
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"


@pytest.fixture(autouse=True)
def builder():
    """The builder's runtime, started for its message."""
    with patch(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime"
    ) as schedule:
        yield schedule


@pytest.fixture
def environment(user, workspace, storage):
    """Two scenarios that each grade "refunded"."""
    documents = [_scenario(name, sub_goals=["refunded"]) for name in NAMES[:2]]
    body = _authoring(
        list(NAMES[:2]),
        **{
            "scenarios.json": json.dumps(documents),
            **{
                f"scenarios/{one['name']}/scenario.json": json.dumps(one)
                for one in documents
            },
        },
    )
    environment = _environment(user, workspace, "variations-env", storage, body=body)
    # Its cases are validated on the defaults, so the runs the fix measures them with may start.
    prove_pair(environment)
    return environment


@pytest.fixture
def source_run(environment):
    """The first scenario failed "refunded"; the second held."""
    run = _run(environment)
    _receipts(run, {KEYS[0]: {"refunded": False}, KEYS[1]: {"refunded": True}})
    return run


@pytest.fixture
def fix_run(source_run, user):
    """Launched, and asked the builder for its variations."""
    fix_run = launch_fix_run(
        source_run,
        target_scenario_keys=[PARENT],
        surfaces=[Surface.PROMPT],
        locked_paths=[],
        budget_usd=5.0,
        max_minutes=30,
        user=user,
    )
    assert variations.advance(str(fix_run.id)) == VariationsStep.WRITING
    fix_run.refresh_from_db()
    return fix_run


def _command(fix_run):
    return HostedHarnessConversationMessage.no_workspace_objects.get(
        conversation__job_id=fix_run.environment_id,
        client_request_id=f"fix-{fix_run.id}-variations",
    )


def _builder_save(environment, numbers=(1, 2, 3), *, extra=()):
    """The workspace the builder saves: the environment's own scenarios, the variations
    it was asked for (with sub-goals of its own choosing), and anything else it wrote."""
    key = environment.payload["metadata"]["authoring_object_key"]
    files = archives.read_archive(archives.get_archive(key))
    documents = json.loads(files["scenarios.json"])
    for written in [*(f"{PARENT}-var{n}" for n in numbers), *extra]:
        document = {
            "name": written,
            "scenario_key": written,
            "folder": f"scenarios/{written}",
            "instruction": f"another caller, {written}",
            "tests": "t",
            "sub_goals": ["greeted"],
        }
        documents.append(document)
        files[f"scenarios/{written}/scenario.json"] = json.dumps(document).encode()
        files[f"scenarios/{written}/ready.py"] = b"def ready(world):\n    return 1\n"
    files["scenarios.json"] = json.dumps(documents).encode()
    return archives.pack_archive(files)


def _turn_ended(command, sequence):
    HostedHarnessConversationEvent.no_workspace_objects.get_or_create(
        event_id=f"turn-{command.id}",
        defaults={
            "conversation": command.conversation,
            "sequence": sequence,
            "kind": "turn_completed",
            "payload": {"command_message_id": str(command.id), "outcome": "success"},
            "digest": "sha256:" + "e" * 64,
            "emitted_at": timezone.now(),
        },
    )


def _land(fix_run, storage, body, *, sequence=1):
    """The builder's turn finished: its checkpoint is promoted as any chat turn's is."""
    command = _command(fix_run)
    _turn_ended(command, 1000 + sequence)
    key, digest = _put_conversation_checkpoint(command.conversation, storage, body)
    return promote_conversation_checkpoint(
        command.conversation,
        object_key=key,
        digest=digest,
        sequence=sequence,
        expected_revision=command.payload["_environment_revision"],
        command=command,
    )


def _private(fix_run):
    fix_run.refresh_from_db()
    return fix_run.suite_version


def _named(fix_run, number):
    return f"{PARENT}-fix{fix_run.id.hex[:8]}-v{number}"


def _base_run(fix_run):
    """The first step's run of the base version, started by its next look."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        assert variations.advance(str(fix_run.id)) == VariationsStep.CHECKING
    return HostedHarnessJob.no_workspace_objects.get(
        fix_run=fix_run, fix_label=VARIATIONS_LABEL
    )


def _finish(run, failed):
    """The base version's run ends; the parent and the variations in ``failed`` fail."""
    _receipts(
        run,
        {
            key: {"refunded": not (key == PARENT or key in failed)}
            for key in run.payload["metadata"]["selected_scenario_keys"]
        },
    )
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(state="completed")


class TestTheBuilderMessage:
    def test_names_each_failing_case_and_needs_nobody_to_confirm(
        self, fix_run, builder
    ):
        command = _command(fix_run)

        assert command.payload["command_kind"] == "fix_variations"
        assert command.payload["from_platform"] is True
        assert command.payload["land_on_turn_complete"] is True
        assert command.payload["_origin"] == "fix"
        assert command.payload["_fix_run_id"] == str(fix_run.id)
        assert f"1. {PARENT}: refunded" in command.content
        assert (
            "<parent key>-var1, <parent key>-var2, <parent key>-var3,"
            " <parent key>-var4, <parent key>-var5, <parent key>-var6"
            in command.content
        )
        assert "Add 6 new scenarios: 6 variations of each of the 1 scenarios" in (
            command.content
        )
        assert "Write every variation in this turn" not in command.content
        # The builder's memory outlives its workspace: it must not answer from it.
        assert (
            "even if you remember writing variations before: none of them is in this workspace"
            in command.content
        )
        assert 'read_skill("write-variations")' in command.content
        assert "load `write-scenarios` only if `write-variations` is unavailable" in (
            command.content
        )
        assert "scenario_writer" in command.content
        assert "setup.py" in command.content
        assert "ready.py" in command.content
        assert "do not call `save_changes`" in command.content
        # Calls aim_for with variations=True and asked_for before briefing parallel
        # writers, prefers unused cells when available, and reuses cells on a narrow grid.
        assert "aim_for" in command.content
        assert "variations=True" in command.content
        assert "every `aim_for` call" in command.content
        assert "aim_for(axes=...)" in command.content
        assert "asked_for" in command.content
        assert '{"task": [...], "disposition": [...]}' in command.content
        assert "not to call `aim_for`" in command.content
        assert "narrow-grid cell-reuse rule" in command.content
        assert command.content.index('read_skill("write-variations")') < (
            command.content.index("`aim_for`")
        )
        assert command.content.index("`aim_for`") < (
            command.content.index("`scenario_writer`")
        )
        assert "coverage cell of its own" in command.content
        assert "interface, interaction or counterparty" in command.content
        assert "reuse a cell with a distinct caller" in command.content
        assert "instead of refusing for grid capacity limits" in command.content
        assert (
            "whose coverage and sub-goals both equal another scenario's."
            not in command.content
        )
        assert "sub_goals, use_case, max_turns" in command.content
        assert "sub_goals, use_case, coverage" not in command.content
        lines = command.content.splitlines()
        header = lines.index(f"1. {PARENT}: refunded")
        inlined = json.loads(lines[header + 1])
        assert inlined == {
            "name": NAMES[0],
            "sub_goals": ["refunded"],
            "instruction": f"call about {NAMES[0]}",
        }
        assert fix_run.step == FixStep.VARIATIONS
        builder.assert_called_once()
        # Asked once, however often the step is looked at.
        assert variations.advance(str(fix_run.id)) == VariationsStep.WRITING
        assert (
            HostedHarnessConversationMessage.no_workspace_objects.filter(
                client_request_id=command.client_request_id
            ).count()
            == 1
        )

    def test_serialized_conversation_hides_fix_variations_and_preserves_sandbox_poll(
        self, fix_run, builder
    ):
        from simulate.services.hosted_harness_conversation import (
            pending_commands,
            serialize_conversation,
        )

        command = _command(fix_run)
        assert command.payload["command_kind"] == variations.FIX_VARIATIONS_COMMAND_KIND

        snapshot = serialize_conversation(command.conversation)
        snap_msg = next(
            m for m in snapshot["messages"] if m["message_id"] == str(command.id)
        )
        assert snap_msg["content"] == ""
        assert (
            snap_msg["payload"]["command_kind"]
            == variations.FIX_VARIATIONS_COMMAND_KIND
        )

        polled = pending_commands(command.conversation, after=0)
        polled_fix = next(
            c for c in polled["commands"] if c["message_id"] == str(command.id)
        )
        assert polled_fix["kind"] == variations.FIX_VARIATIONS_COMMAND_KIND
        assert polled_fix["payload"]["content"] == command.content

    def test_serialize_message_normalizes_legacy_fix_origin_and_keeps_other_origins(
        self, fix_run, builder
    ):
        from simulate.services.hosted_harness_conversation import (
            _serialize_message,
            enqueue_message,
        )

        _command(fix_run)

        _conv, legacy_cmd, _ = enqueue_message(
            fix_run.environment,
            content="internal-legacy-briefing",
            client_request_id="legacy-fix-variations",
            kind="user_message",
            payload={"from_platform": True},
            server_payload={
                "_origin": variations.FIX_ORIGIN,
                "_fix_run_id": str(fix_run.id),
            },
        )
        legacy_serialized = _serialize_message(legacy_cmd)
        assert legacy_serialized["content"] == ""
        assert (
            legacy_serialized["payload"]["command_kind"]
            == variations.FIX_VARIATIONS_COMMAND_KIND
        )

        _conv, evidence_cmd, _ = enqueue_message(
            fix_run.environment,
            content="evidence-briefing",
            client_request_id="evidence-origin-msg",
            kind="user_message",
            payload={"from_platform": True},
            server_payload={"_origin": "evidence"},
        )
        evidence_serialized = _serialize_message(evidence_cmd)
        assert evidence_serialized["content"] == "evidence-briefing"
        assert evidence_serialized["payload"]["command_kind"] == "user_message"

        _conv, user_msg, _ = enqueue_message(
            fix_run.environment,
            content="plain-user-message",
            client_request_id="normal-user-msg",
        )
        user_serialized = _serialize_message(user_msg)
        assert user_serialized["content"] == "plain-user-message"
        assert user_serialized["payload"]["command_kind"] == "user_message"

    def test_inlines_compact_parent_authoring_fields_without_reading_storage(
        self, source_run, user
    ):
        rich_parent = {
            "scenario_key": PARENT,
            "name": "Refund Damaged Item",
            "folder": f"scenarios/{PARENT}",
            "use_case": "refunds",
            "max_turns": 12,
            "keywords": ["refund", "damaged"],
            "sub_goals": ["refunded"],
            "coverage": {"task": "refund", "interface": "phone"},
            "persona": {"name": "Asha", "tone": "direct"},
            "instruction": "Ask for a refund on damaged item ORD-42.",
            "solution": [{"tool": "issue_refund"}],
            "fixture": {"order_id": "ORD-42"},
            "setup_code": "def setup(world):\n    world.add_order('ORD-42')\n",
            "ready_code": "def ready(world):\n    return True\n",
            "negative_controls": ["never refund without verifying order"],
            "surface_task": {"kind": "voice"},
            "actors": [{"role": "caller", "id": "asha"}],
            "faults": [{"tool": "lookup_order", "mode": "timeout"}],
            "starts_with": "caller",
            "pre_run": [{"role": "user", "content": "hi"}],
            "background_noise": False,
            "call_direction": "inbound",
            "caller_awareness": "aware",
            "answered_by": "agent",
            "voicemail_style": "none",
            "limits": {"max_calls": 1},
            "variables": {"currency": "USD"},
            # Empty or non-authoring fields are omitted.
            "empty_text": "",
            "empty_list": [],
            "empty_dict": {},
            "empty_none": None,
            "tests": "legacy test summary",
            "unexpected_blob": "ignored",
        }
        suite_version = source_run.suite_version
        suite_version.documents = {
            **(suite_version.documents or {}),
            "scenarios": [rich_parent],
        }
        suite_version.save(update_fields=["documents"])
        fix_run = launch_fix_run(
            source_run,
            target_scenario_keys=[PARENT],
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=5.0,
            max_minutes=30,
            user=user,
        )

        with (
            patch.object(
                archives, "get_archive", side_effect=AssertionError("storage read")
            ),
            patch.object(
                drafts, "piece_files", side_effect=AssertionError("storage read")
            ),
        ):
            assert variations.advance(str(fix_run.id)) == VariationsStep.WRITING

        lines = _command(fix_run).content.splitlines()
        header = lines.index(f"1. {PARENT}: refunded")
        inlined = json.loads(lines[header + 1])
        assert inlined["instruction"] == rich_parent["instruction"]
        assert inlined["persona"] == rich_parent["persona"]
        assert inlined["sub_goals"] == ["refunded"]
        assert inlined["solution"] == rich_parent["solution"]
        assert inlined["setup_code"] == rich_parent["setup_code"]
        assert inlined["ready_code"] == rich_parent["ready_code"]
        assert inlined["negative_controls"] == rich_parent["negative_controls"]
        assert inlined["background_noise"] is False
        assert inlined["variables"] == {"currency": "USD"}
        assert set(inlined) == {
            "name",
            "folder",
            "use_case",
            "max_turns",
            "keywords",
            "sub_goals",
            "coverage",
            "persona",
            "instruction",
            "solution",
            "fixture",
            "setup_code",
            "ready_code",
            "negative_controls",
            "surface_task",
            "actors",
            "faults",
            "starts_with",
            "pre_run",
            "background_noise",
            "call_direction",
            "caller_awareness",
            "answered_by",
            "voicemail_style",
            "limits",
            "variables",
        }

    def test_parent_documents_indexes_token_fallback_and_caps_oversized_blobs(
        self, source_run, user
    ):
        real_instruction = "Verify order ORD-99 before issuing a refund."
        real_setup = "def setup(world):\n    world.seed_orders(3)\n"
        suite_version = source_run.suite_version
        suite_version.documents = {
            **(suite_version.documents or {}),
            "scenarios": [
                {
                    "name": "Refund Case",
                    "instruction": real_instruction,
                    "setup_code": real_setup,
                    "sub_goals": ["refunded"],
                    "fixture": {
                        "screenshot": "data:image/png;base64," + "A" * 25_000,
                        "blob": "X" * 25_000,
                    },
                },
                {
                    "name": "Display Title",
                    "folder": "scenarios/Folder-Only",
                    "instruction": "Matched via folder slug.",
                },
            ],
        }
        suite_version.save(update_fields=["documents"])
        fix_run = launch_fix_run(
            source_run,
            target_scenario_keys=[PARENT],
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=5.0,
            max_minutes=30,
            user=user,
        )

        docs = variations._parent_documents(fix_run)
        assert "refund_case" in docs
        assert "refund case" in docs
        assert docs["folder_only"]["instruction"] == "Matched via folder slug."
        assert docs["refund_case"]["instruction"] == real_instruction
        assert docs["refund_case"]["setup_code"] == real_setup
        assert "omitted base64 data URI" in docs["refund_case"]["fixture"]["screenshot"]
        assert len(variations._parent_json(docs["refund_case"])) <= (
            variations._MAX_PARENT_DOCUMENT_CHARS
        )

        message = variations._message({"refund-case": ["refunded"]}, documents=docs)
        lines = message.splitlines()
        header = lines.index("1. refund-case: refunded")
        assert json.loads(lines[header + 1])["instruction"] == real_instruction

        oversized_core = variations._compact_parent_document(
            {
                "name": "Huge",
                "keywords": ["refund"],
                "sub_goals": ["refunded"],
                "ready_code": "R" * 400,
                "setup_code": "B" * 400,
                "instruction": "A" * 400,
            },
            max_chars=650,
        )
        assert oversized_core["name"] == "Huge"
        assert oversized_core["keywords"] == ["refund"]
        assert oversized_core["sub_goals"] == ["refunded"]
        assert "omitted:" in oversized_core["ready_code"]
        assert "omitted:" in oversized_core["setup_code"]
        assert oversized_core["instruction"].startswith("A" * 100)
        assert len(variations._parent_json(oversized_core)) <= 650

    def test_falls_back_cleanly_when_suite_version_or_documents_lacks_parent(
        self, source_run, user
    ):
        suite_version = source_run.suite_version
        suite_version.documents = {
            "scenarios": [{"scenario_key": "other-case", "instruction": "other"}]
        }
        suite_version.save(update_fields=["documents"])
        fix_run = launch_fix_run(
            source_run,
            target_scenario_keys=[PARENT],
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=5.0,
            max_minutes=30,
            user=user,
        )

        assert variations.advance(str(fix_run.id)) == VariationsStep.WRITING
        content = _command(fix_run).content
        assert content.endswith(
            f"Parents (key: the sub-goals that did not hold):\n1. {PARENT}: refunded"
        )
        assert "other-case" not in content

        assert variations._parent_documents(SimpleNamespace(source_run=None)) == {}
        assert (
            variations._parent_documents(
                SimpleNamespace(source_run=SimpleNamespace(suite_version=None))
            )
            == {}
        )
        assert variations._message({PARENT: ["refunded"]}, documents={}).endswith(
            f"Parents (key: the sub-goals that did not hold):\n1. {PARENT}: refunded"
        )

    def test_a_builder_turn_that_failed_ends_the_fix_with_its_reason(self, fix_run):
        command = _command(fix_run)
        HostedHarnessConversationEvent.no_workspace_objects.create(
            event_id="turn-1",
            conversation=command.conversation,
            sequence=1,
            kind="turn_completed",
            payload={"command_message_id": str(command.id), "outcome": "failed"},
            digest="sha256:" + "e" * 64,
            emitted_at=timezone.now(),
        )

        assert variations.advance(str(fix_run.id)) == VariationsStep.ENDED
        fix_run.refresh_from_db()
        assert (fix_run.state, fix_run.failure["code"]) == (
            AgentFixRun.State.FAILED,
            "fix_variations_failed",
        )

    def test_a_builder_command_that_failed_ends_the_fix_as_failed(self, fix_run):
        command = _command(fix_run)
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            id=command.id
        ).update(state=HostedHarnessConversationMessage.State.FAILED)

        assert variations.advance(str(fix_run.id)) == VariationsStep.ENDED
        fix_run.refresh_from_db()
        assert (fix_run.state, fix_run.failure["code"]) == (
            AgentFixRun.State.FAILED,
            "fix_variations_failed",
        )

    def test_an_error_a_later_look_would_hit_again_ends_the_fix(
        self, source_run, user, settings
    ):
        settings.HARNESS_PUBLIC_BASE_URL = "http://platform.example.test"
        fix_run = launch_fix_run(
            source_run,
            target_scenario_keys=[PARENT],
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=5.0,
            max_minutes=30,
            user=user,
        )

        assert variations.advance(str(fix_run.id)) == VariationsStep.ENDED

        fix_run.refresh_from_db()
        assert (fix_run.state, fix_run.failure["code"]) == (
            AgentFixRun.State.FAILED,
            "fix_variations_failed",
        )
        assert not HostedHarnessConversationMessage.no_workspace_objects.filter(
            client_request_id=f"fix-{fix_run.id}-variations"
        ).exists()

    def test_a_builder_turn_that_saved_nothing_ends_the_fix_soon_after(self, fix_run):
        command = _command(fix_run)
        _turn_ended(command, 1)

        # Its save may still be on its way.
        assert variations.advance(str(fix_run.id)) == VariationsStep.WRITING
        HostedHarnessConversationEvent.no_workspace_objects.filter(
            event_id=f"turn-{command.id}"
        ).update(emitted_at=timezone.now() - timedelta(minutes=5))

        assert variations.advance(str(fix_run.id)) == VariationsStep.ENDED
        fix_run.refresh_from_db()
        assert (fix_run.state, fix_run.failure["code"]) == (
            AgentFixRun.State.FAILED,
            "fix_variations_failed",
        )


class TestThePrivateSuite:
    @pytest.mark.parametrize(
        ("keys", "collide"),
        [
            (("Case-1", "case_1"), True),
            (("case_1", "Case-1"), True),
            (("Case-1", "case_2"), False),
        ],
    )
    def test_pinned_parent_goals_require_distinct_checkpoint_keys(
        self, keys, collide, environment, fix_run
    ):
        goals = {key: ["refunded" if key == "Case-1" else "booked"] for key in keys}
        documents = [
            _scenario(key, scenario_key=key, sub_goals=goals[key]) for key in keys
        ]
        pinned = {
            "scenarios.json": json.dumps(documents).encode(),
            **{
                f"scenarios/{one['name']}/scenario.json": json.dumps(one).encode()
                for one in documents
            },
        }
        files = archives.read_archive(
            _builder_save(
                environment, numbers=(), extra=[f"{key}-var1" for key in keys]
            )
        )
        env_files = drafts.piece_files(
            environment, "environment", fix_run.source_run.environment_version
        )
        with (
            patch.object(drafts, "piece_files", side_effect=[pinned, env_files]),
            patch.object(variations, "failing_targets", return_value=goals),
        ):
            if collide:
                with pytest.raises(HostedHarnessError) as error:
                    variations._private_suite(environment, fix_run, files)
                assert error.value.code == "conversation_checkpoint_invalid"
                return
            _, parents, written = variations._private_suite(environment, fix_run, files)

        assert {
            parents[one["scenario_key"]]: one["sub_goals"] for one in written
        } == goals

    def test_holds_the_run_s_suite_and_the_renamed_variations_with_their_case_s_sub_goals(
        self, environment, source_run, fix_run, storage
    ):
        default = environment.suite_version_id
        live = set(
            HostedHarnessScenario.no_workspace_objects.filter(
                job=environment
            ).values_list("scenario_key", flat=True)
        )

        _land(fix_run, storage, _builder_save(environment, extra=["fresh-idea"]))

        version = _private(fix_run)
        names = [_named(fix_run, n) for n in (1, 2, 3)]
        assert (
            version.fix_run_id,
            version.status,
            version.version_number,
            version.origin,
            version.parent_id,
            version.authored_against_id,
        ) == (
            fix_run.id,
            "active",
            None,
            "fix",
            source_run.suite_version_id,
            source_run.environment_version_id,
        )
        assert version.documents["variations"] == dict.fromkeys(names, PARENT)
        # The private suite copies member snapshots, not the identities of existing cases.
        inherited = HarnessSuiteMember.no_workspace_objects.filter(
            scenario_key__in=KEYS
        ).values_list("scenario_key", "scenario_id")
        assert set(inherited.filter(suite_version=version)) == set(
            inherited.filter(suite_version_id=source_run.suite_version_id)
        )
        members = dict(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version=version
            ).values_list("scenario_key", "content")
        )
        # Not what the builder wrote besides, and each with its case's sub-goals.
        assert set(members) == {*KEYS, *names}
        assert all(members[name]["sub_goals"] == ["refunded"] for name in names)
        stored = archives.read_archive(archives.get_archive(version.archive_object_key))
        document = json.loads(stored[f"scenarios/{names[0]}/scenario.json"])
        assert (document["name"], document["sub_goals"]) == (names[0], ["refunded"])
        assert f"scenarios/{PARENT}-var1/scenario.json" not in stored
        # The environment's suite, scenarios and drafts are as they were.
        environment.refresh_from_db()
        assert environment.suite_version_id == default
        assert drafts.open_draft(environment, "suite") is None
        assert (
            set(
                HostedHarnessScenario.no_workspace_objects.filter(
                    job=environment
                ).values_list("scenario_key", flat=True)
            )
            == live
        )

    def test_takes_only_the_variations_whatever_else_the_workspace_holds(
        self, environment, source_run, fix_run, storage
    ):
        # The builder works on the environment's unsaved changes, if a user opened some:
        # here an edit to an existing scenario and a new one.
        body = _builder_save(environment, extra=["fresh-idea"])
        files = archives.read_archive(body)
        documents = json.loads(files["scenarios.json"])
        for one in documents:
            if one.get("scenario_key") == KEYS[1]:
                one["instruction"] = "an unsaved edit"
        files["scenarios.json"] = json.dumps(documents).encode()

        _land(fix_run, storage, archives.pack_archive(files))

        source = dict(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id=source_run.suite_version_id
            ).values_list("scenario_key", "content")
        )
        private = dict(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version=_private(fix_run)
            ).values_list("scenario_key", "content")
        )
        assert {key: private[key] for key in source} == source
        assert "fresh-idea" not in private

    def test_finds_a_variation_whose_key_the_builder_had_to_suffix(
        self, environment, fix_run, storage
    ):
        # A key the environment retired comes back as "<key>-2"; its name stays.
        files = archives.read_archive(_builder_save(environment))
        documents = json.loads(files["scenarios.json"])
        for one in documents:
            if one["scenario_key"].startswith(f"{PARENT}-var"):
                one["name"] = one["scenario_key"].replace("-", "_")
                one["scenario_key"] = f"{one['scenario_key']}-2"
        files["scenarios.json"] = json.dumps(documents).encode()

        _land(fix_run, storage, archives.pack_archive(files))

        assert set(_private(fix_run).documents["variations"]) == {
            _named(fix_run, n) for n in (1, 2, 3)
        }

    def test_is_listed_nowhere_picked_by_no_other_run_and_never_the_default(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment))
        version = _private(fix_run)
        environment.refresh_from_db()

        listed = [one["id"] for one in list_versions(environment)["suite"]]
        with pytest.raises(HostedHarnessError) as picked:
            create_selected_harness_run(
                environment,
                scenario_keys=[PARENT],
                trials=1,
                idempotency_key="someone-else",
                picks=VersionPicks(suite_version_id=version.id),
            )
        with pytest.raises(HostedHarnessError) as moved:
            move_default(
                environment,
                "suite",
                version.id,
                expected_default_id=environment.suite_version_id,
            )

        assert str(version.id) not in listed
        assert picked.value.code == moved.value.code == "version_not_pickable"
        # The fix's own check runs run it.
        options = agent_kind(environment).run_options(
            fix_run, str(fix_run.base_agent_version_id)
        )
        assert options["picks"].suite_version_id == version.id

    def test_the_chat_s_sandbox_holding_the_variations_never_saves_a_draft(
        self, environment, fix_run, storage
    ):
        conversation = _command(fix_run).conversation
        token = drafts.compose_workspace(environment, conversation).token

        _land(fix_run, storage, _builder_save(environment))

        environment.refresh_from_db()
        published = environment.payload["metadata"]["conversation_checkpoints"][
            str(conversation.id)
        ]
        assert drafts.expected_for(published, token) is None

    def test_a_save_while_the_builder_works_neither_lands_nor_ends_the_fix(
        self, environment, fix_run, storage
    ):
        command = _command(fix_run)
        conversation = command.conversation
        token = drafts.compose_workspace(environment, conversation).token
        # The builder saves its workspace before it has written anything.
        key, digest = _put_conversation_checkpoint(
            conversation, storage, _builder_save(environment, ())
        )
        # The turn is running: its command was delivered to the builder.
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            id=command.id
        ).update(state="delivered")
        conversation.latest_workspace_object_key = key
        conversation.latest_workspace_digest = digest
        conversation.save(
            update_fields=["latest_workspace_object_key", "latest_workspace_digest"]
        )

        published = publish_conversation_workspace(conversation, digest=digest)

        assert (published["applied"], published["code"]) == (
            False,
            "fix_variations_not_final",
        )
        fix_run.refresh_from_db()
        assert (fix_run.state, fix_run.suite_version_id) == (
            AgentFixRun.State.RUNNING,
            None,
        )
        assert drafts.open_draft(environment, "suite") is None
        environment.refresh_from_db()
        checkpoint = environment.payload["metadata"]["conversation_checkpoints"][
            str(conversation.id)
        ]
        assert drafts.expected_for(checkpoint, token) is None

    def test_is_made_once_however_often_the_save_lands(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment))
        first = _private(fix_run)
        _land(fix_run, storage, _builder_save(environment, (1, 2)), sequence=2)

        assert _private(fix_run).id == first.id
        assert (
            HarnessSuiteVersion.no_workspace_objects.filter(fix_run=fix_run).count()
            == 1
        )

    def test_a_save_delivered_again_leaves_the_chat_s_new_workspace_alone(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment))
        # The user's next turn works from a workspace composed after the landing.
        token = _token(environment, fix_run)

        _land(fix_run, storage, _builder_save(environment), sequence=2)

        assert not _outdated(environment, fix_run, token)

    def test_a_save_without_variations_ends_the_fix(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment, (), extra=["fresh-idea"]))

        fix_run.refresh_from_db()
        assert (fix_run.state, fix_run.failure["code"], fix_run.suite_version_id) == (
            AgentFixRun.State.TOO_FEW_CASES,
            "fix_variations_none",
            None,
        )
        assert fix_run.failure["message"] == (
            "The run had 1 failing case. The builder wrote no usable variations of"
            " them, and an epoch needs 4."
        )
        assert fix_run.request["variations_pending"] is False
        assert fix_run.request["variation_parents"] == {}

    def test_end_zero_variations_is_atomic_when_close_fails(self, fix_run):
        assert variations.advance(str(fix_run.id)) == VariationsStep.WRITING
        fix_run.refresh_from_db()
        assert fix_run.state == AgentFixRun.State.RUNNING
        assert fix_run.request["variations_pending"] is True

        with patch.object(variations, "_end", side_effect=RuntimeError("db blip")):
            with pytest.raises(RuntimeError, match="db blip"):
                variations._end_zero_variations(fix_run)

        fix_run.refresh_from_db()
        assert fix_run.state == AgentFixRun.State.RUNNING
        assert fix_run.request["variations_pending"] is True

    def test_end_zero_variations_returns_writing_when_suite_already_landed(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment))
        fix_run.refresh_from_db()
        assert fix_run.state == AgentFixRun.State.RUNNING
        assert fix_run.suite_version_id is not None

        assert variations._end_zero_variations(fix_run) == VariationsStep.WRITING

        fix_run.refresh_from_db()
        assert fix_run.state == AgentFixRun.State.RUNNING
        assert fix_run.request["variations_pending"] is True


class TestTheStepsTime:
    """The first step's cap follows the time its run is allowed, not a fixed one."""

    def _runtime(self, job, seconds):
        payload = {**job.payload, "runtime": {**job.payload["runtime"]}}
        payload["runtime"]["max_duration_seconds"] = seconds
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(payload=payload)

    @pytest.mark.parametrize(
        ("environment_seconds", "minutes"),
        # The builder's 60, the run's own limit, and the 15-minute grace. At floor 4,
        # 1 failing case oversamples to 6 variations, so the check run takes at least 7 x 6 min.
        [(600, 60 + 42 + 15), (3 * 3600, 60 + 180 + 15)],
    )
    def test_before_its_run_it_is_the_limit_that_run_will_get(
        self, environment, fix_run, environment_seconds, minutes
    ):
        self._runtime(environment, environment_seconds)
        fix_run.refresh_from_db()

        assert variations_minutes(fix_run) == minutes
        assert variations.step_minutes(str(fix_run.id), VariationsStep.WRITING) == 60
        assert (
            variations.step_minutes(str(fix_run.id), VariationsStep.CHECKING) == minutes
        )
        assert variations.step_minutes(str(fix_run.id), VariationsStep.WAITING) == 0

    def test_once_its_run_exists_it_is_that_run_s_limit_and_the_fix_s_deadline_follows(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment))
        run = _base_run(fix_run)
        # A voice suite's run may be allowed far more than the old fixed 90 minutes.
        self._runtime(run, 4 * 3600)
        fix_run.refresh_from_db()

        assert variations_minutes(fix_run) == 60 + 240 + 15
        start = fix_run.started_at or fix_run.created_at
        assert fix_deadline(fix_run) == start + timedelta(minutes=30 + 60 + 240 + 15)


class TestSettle:
    def test_variations_the_base_version_fails_become_targets_and_the_fix_s_time_starts(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment))
        names = [_named(fix_run, n) for n in (1, 2, 3)]
        run = _base_run(fix_run)
        _finish(run, failed=names)
        started = fix_run.started_at

        assert run.payload["metadata"]["trials"] == 1
        assert run.payload["metadata"]["selected_scenario_keys"] == [PARENT, *names]
        assert variations.advance(str(fix_run.id)) == VariationsStep.DONE

        fix_run.refresh_from_db()
        request = FixRequest.model_validate(fix_run.request)
        assert request.variations_pending is False
        assert request.target_scenario_keys == [PARENT, *names]
        assert request.variation_parents == dict.fromkeys(names, PARENT)
        assert request.failing_sub_goals == ["refunded"]
        assert fix_run.started_at > started
        # The engine's brief: the fix's suite, and each variation's failing trial.
        brief = engine_brief(fix_run)
        assert {one.key for one in brief.inventory} == {*KEYS, *names}
        assert {one.scenario_key for one in brief.source_failures} == {PARENT, *names}
        assert variations.advance(str(fix_run.id)) == VariationsStep.DONE

    @staticmethod
    def _launched_on(fix_run, locked_version):
        """``fix_run``'s request as a launch on ``locked_version`` records it: the
        locked version, and its failing test-split case held back."""
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            request={
                **fix_run.request,
                "locked_version_id": str(locked_version.id),
                "held_back_scenario_keys": [PARENT],
            }
        )

    def test_on_a_locked_version_a_test_split_case_s_variations_are_held_back_with_it(
        self, environment, source_run, fix_run, storage
    ):
        self._launched_on(
            fix_run, _locked_version(source_run, test=[PARENT], train=[KEYS[1]])
        )
        _land(fix_run, storage, _builder_save(environment))
        names = [_named(fix_run, n) for n in (1, 2, 3)]
        _finish(_base_run(fix_run), failed=names)

        assert variations.advance(str(fix_run.id)) == VariationsStep.DONE

        fix_run.refresh_from_db()
        request = FixRequest.model_validate(fix_run.request)
        # A sample holds none back below twelve cases; the test split holds them all.
        assert request.held_back_scenario_keys == [PARENT, *names]

    def test_an_unlock_after_the_launch_keeps_the_test_split_held_back(
        self, environment, source_run, fix_run, storage
    ):
        locked = _locked_version(source_run, test=[PARENT], train=[KEYS[1]])
        self._launched_on(fix_run, locked)
        locked.unlocked_at = timezone.now()
        locked.save(update_fields=["unlocked_at"])
        _land(fix_run, storage, _builder_save(environment))
        names = [_named(fix_run, n) for n in (1, 2, 3)]
        _finish(_base_run(fix_run), failed=names)

        assert variations.advance(str(fix_run.id)) == VariationsStep.DONE

        fix_run.refresh_from_db()
        request = FixRequest.model_validate(fix_run.request)
        # The launch picked the locked version: its unlock changes nothing.
        assert request.held_back_scenario_keys == [PARENT, *names]

    def test_off_a_lock_a_case_the_launch_held_back_keeps_its_variations_held_back(
        self, environment, source_run, fix_run, storage
    ):
        # Launched off any locked version, with a case an earlier lock tested: the
        # launch held it back, however few the cases.
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            request={**fix_run.request, "held_back_scenario_keys": [PARENT]}
        )
        _land(fix_run, storage, _builder_save(environment))
        names = [_named(fix_run, n) for n in (1, 2, 3)]
        _finish(_base_run(fix_run), failed=names)

        assert variations.advance(str(fix_run.id)) == VariationsStep.DONE

        fix_run.refresh_from_db()
        request = FixRequest.model_validate(fix_run.request)
        assert request.locked_version_id is None
        assert request.held_back_scenario_keys == [PARENT, *names]

    def test_a_lock_after_the_launch_keeps_the_launch_s_sample(
        self, environment, source_run, fix_run, storage
    ):
        _locked_version(source_run, test=[PARENT], train=[KEYS[1]])
        _land(fix_run, storage, _builder_save(environment))
        names = [_named(fix_run, n) for n in (1, 2, 3)]
        _finish(_base_run(fix_run), failed=names)

        assert variations.advance(str(fix_run.id)) == VariationsStep.DONE

        fix_run.refresh_from_db()
        request = FixRequest.model_validate(fix_run.request)
        # Launched off any locked version: a sample, which holds none back below twelve.
        assert request.held_back_scenario_keys == []

    def test_too_few_failing_even_so_ends_with_its_reason_and_keeps_what_it_found(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment))
        kept = _named(fix_run, 2)
        _finish(_base_run(fix_run), failed=[kept])

        assert variations.advance(str(fix_run.id)) == VariationsStep.ENDED

        fix_run.refresh_from_db()
        assert fix_run.state == AgentFixRun.State.TOO_FEW_CASES
        assert fix_run.failure["code"] == "fix_targets_too_few"
        assert fix_run.failure["message"] == (
            "The run had 1 failing case. The builder wrote 3 variations of them, and 1"
            " failed on the current version: 2 failing cases, and an epoch needs 4."
        )
        assert fix_run.request["variation_parents"] == {kept: PARENT}
        assert fix_run.suite_version.fix_run_id == fix_run.id
        # A variation the base version passed is no case of the fix.
        assert {one.key for one in inventory(fix_run)} == {*KEYS, kept}

    def test_the_dataset_rows_its_run_added_are_removed_when_the_fix_ends(
        self, environment, fix_run, storage
    ):
        dataset = environment.run_test.scenarios.get().dataset
        before = set(dataset.row_set.filter(deleted=False).values_list("id", flat=True))
        _land(fix_run, storage, _builder_save(environment))
        _base_run(fix_run)
        bound = list(
            HostedHarnessScenario._base_manager.filter(
                job=environment, scenario_key__startswith=f"{PARENT}-fix"
            )
        )
        added = {one.dataset_row_id for one in bound}
        assert len(added) == 3 and None not in added

        close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)

        assert (
            set(dataset.row_set.filter(deleted=False).values_list("id", flat=True))
            == before
        )
        assert Row.all_objects.filter(id__in=added, deleted=True).count() == 3
        scenario = environment.run_test.scenarios.get()
        assert scenario.metadata["persona_count"] == len(before)
        # Unbound: a retry's run of the same variations binds rows of its own.
        assert not HostedHarnessScenario._base_manager.filter(
            id__in=[one.id for one in bound], scenario__isnull=False
        ).exists()

    def test_the_environment_s_shared_scenario_stays_whatever_a_variation_holds(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment))
        _base_run(fix_run)
        shared = environment.run_test.scenarios.get()
        # Bound to the shared scenario without a row of its own.
        HostedHarnessScenario._base_manager.filter(
            job=environment, scenario_key=_named(fix_run, 1)
        ).update(dataset_row=None)

        close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)

        shared.refresh_from_db()
        assert shared.deleted is False

    def test_too_few_is_decided_and_closed_together_through_an_outage(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment))
        _finish(_base_run(fix_run), failed=[_named(fix_run, 2)])

        with (
            patch.object(
                variations, "close_fix_run", side_effect=OperationalError("gone")
            ),
            pytest.raises(OperationalError),
        ):
            variations.advance(str(fix_run.id))

        # The next look decides again: the engine never starts below the floor.
        assert variations.advance(str(fix_run.id)) == VariationsStep.ENDED
        fix_run.refresh_from_db()
        assert fix_run.state == AgentFixRun.State.TOO_FEW_CASES

    def test_a_legacy_environment_s_scenarios_for_the_variations_are_removed(
        self, environment, fix_run, storage
    ):
        from simulate.services.alk_simulate_ingestion import (
            _create_persona_scenarios_legacy,
        )

        _land(fix_run, storage, _builder_save(environment))
        _base_run(fix_run)
        run_test = environment.run_test
        shared = run_test.scenarios.get()
        # Built before grouped datasets: each persona got a scenario of its own.
        [legacy] = _create_persona_scenarios_legacy(
            environment.organization,
            environment.workspace,
            run_test.agent_definition,
            [{"name": "caller", "situation": "a variation"}],
        )
        run_test.scenarios.add(legacy)
        HostedHarnessScenario._base_manager.filter(
            job=environment, scenario_key=_named(fix_run, 1)
        ).update(scenario=legacy, dataset_row=None)

        close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)

        legacy.refresh_from_db()
        shared.refresh_from_db()
        assert (legacy.deleted, shared.deleted) == (True, False)
        assert not run_test.scenarios.filter(id=legacy.id).exists()

    def test_a_retry_of_a_fix_that_failed_in_its_first_step_reuses_what_it_finished(
        self, environment, fix_run, storage, user, builder
    ):
        _land(fix_run, storage, _builder_save(environment))
        variations_run = _base_run(fix_run)
        _finish(variations_run, failed=[_named(fix_run, n) for n in (1, 2, 3)])
        # The step ends before it settles: its cap, say.
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={"code": "fix_variations_timeout", "message": "m"},
        )
        builder.reset_mock()

        retried = retry_fix_run(
            AgentFixRun.no_workspace_objects.get(id=fix_run.id), user=user
        )

        assert FixRequest.model_validate(retried.request).variations_pending is True
        assert retried.suite_version_id == _private(fix_run).id
        assert variations.advance(str(retried.id)) == VariationsStep.DONE
        retried.refresh_from_db()
        # No builder message and no second run of the base version: both are reused.
        builder.assert_not_called()
        assert not HostedHarnessJob.no_workspace_objects.filter(
            fix_run=retried
        ).exists()
        assert retried.request["variation_parents"] == {
            _named(fix_run, n): PARENT for n in (1, 2, 3)
        }

    def test_a_retry_of_a_fix_that_failed_while_the_builder_wrote_asks_again(
        self, fix_run, user
    ):
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={"code": "fix_variations_timeout", "message": "m"},
        )

        retried = retry_fix_run(
            AgentFixRun.no_workspace_objects.get(id=fix_run.id), user=user
        )

        assert variations.advance(str(retried.id)) == VariationsStep.WRITING
        assert _command(retried).payload["_fix_run_id"] == str(retried.id)

    def test_a_retry_that_asks_the_builder_again_refuses_variations_that_do_not_fit(
        self, fix_run, user
    ):
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={"code": "fix_variations_timeout", "message": "m"},
        )

        # The environment's suite grew since the launch: its variations no longer fit.
        with (
            patch("simulate.services.agent_fix_runs.CHAT_CHECKPOINT_MAX_SCENARIOS", 1),
            pytest.raises(HostedHarnessError) as refused,
        ):
            retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=fix_run.id), user=user
            )

        assert (refused.value.code, refused.value.status_code) == (
            "scenario_limit_exceeded",
            422,
        )
        assert not AgentFixRun.no_workspace_objects.filter(
            retried_from=fix_run
        ).exists()


def _token(environment, fix_run):
    """The chat workspace's draft basis now: a save from a sandbox holding an older
    token is refused."""
    return drafts.compose_workspace(environment, _command(fix_run).conversation).token


def _outdated(environment, fix_run, token):
    environment.refresh_from_db()
    checkpoint = environment.payload["metadata"]["conversation_checkpoints"][
        str(_command(fix_run).conversation_id)
    ]
    return drafts.expected_for(checkpoint, token) is None


def _bound(environment, fix_run):
    return HostedHarnessScenario._base_manager.filter(
        job=environment,
        scenario_key__startswith=f"{PARENT}-fix{fix_run.id.hex[:8]}",
        scenario__isnull=False,
    )


class TestWhatAFixLeavesBehind:
    def test_a_fix_stopped_while_its_message_waits_withdraws_it_and_outdates_the_chat(
        self, environment, fix_run
    ):
        token = _token(environment, fix_run)

        # The patch outlives the commit callbacks, which run as the capture ends.
        with (
            patch("simulate.tasks.harness_nudges.schedule_sandbox_stop") as stop,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)

        assert _command(fix_run).state == HostedHarnessConversationMessage.State.FAILED
        assert _outdated(environment, fix_run, token)
        # Not started: no sandbox ran it.
        stop.assert_not_called()

    def test_a_fix_stopped_while_the_builder_runs_its_turn_ends_that_turn(
        self, environment, fix_run
    ):
        command = _command(fix_run)
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            id=command.id
        ).update(state=HostedHarnessConversationMessage.State.DELIVERED)
        lease = _lease(command.conversation)

        # The patch outlives the commit callbacks, which run as the capture ends.
        with (
            patch("simulate.tasks.harness_nudges.schedule_sandbox_stop") as stop,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)

        lease.refresh_from_db()
        assert lease.state == HostedHarnessConversationLease.State.EXPIRED
        stop.assert_called_once_with(str(command.conversation_id), lease.provider_ref)
        assert _command(fix_run).state == HostedHarnessConversationMessage.State.FAILED

    def test_a_failed_sandbox_stop_retains_marker_and_still_restarts_waiting_messages(
        self, environment, fix_run
    ):
        from simulate.services.hosted_harness_conversation import enqueue_message

        command = _command(fix_run)
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            id=command.id
        ).update(state=HostedHarnessConversationMessage.State.DELIVERED)
        lease = _lease(command.conversation)
        enqueue_message(
            environment,
            content="follow up after fix",
            client_request_id="after-fix-waiting",
        )

        with (
            patch(
                "simulate.tasks.harness_nudges.schedule_sandbox_stop",
                side_effect=TimeoutError("temporal frontend unreachable"),
            ),
            patch(
                "simulate.services.chat_sandbox_cleanup.retain_pending_sandbox_stop",
                return_value=True,
            ) as retained,
            patch(
                "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime"
            ) as restart,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)

        lease.refresh_from_db()
        assert lease.state == HostedHarnessConversationLease.State.EXPIRED
        retained.assert_called_once_with(
            str(command.conversation_id), lease.provider_ref
        )
        restart.assert_called_once()
        assert restart.call_args.args[0] == str(command.conversation_id)

    def test_a_failed_builder_turn_outdates_the_chat_s_workspace(
        self, environment, fix_run
    ):
        command = _command(fix_run)
        token = _token(environment, fix_run)
        HostedHarnessConversationEvent.no_workspace_objects.create(
            event_id="turn-failed",
            conversation=command.conversation,
            sequence=1,
            kind="turn_completed",
            payload={"command_message_id": str(command.id), "outcome": "failed"},
            digest="sha256:" + "e" * 64,
            emitted_at=timezone.now(),
        )

        assert variations.advance(str(fix_run.id)) == VariationsStep.ENDED

        # Whatever it wrote before it failed never reaches a draft.
        assert _outdated(environment, fix_run, token)

    def test_an_older_fix_s_late_close_leaves_its_retry_s_rows(
        self, environment, fix_run, storage, user
    ):
        _land(fix_run, storage, _builder_save(environment))
        _finish(_base_run(fix_run), failed=[_named(fix_run, n) for n in (1, 2, 3)])
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={"code": "fix_variations_timeout", "message": "m"},
        )
        retried = retry_fix_run(
            AgentFixRun.no_workspace_objects.get(id=fix_run.id), user=user
        )
        assert variations.advance(str(retried.id)) == VariationsStep.DONE
        # The retry runs the same variations: it binds rows of its own.
        with TestCase.captureOnCommitCallbacks(execute=True):
            start_check_run(
                AgentFixRun.no_workspace_objects.get(id=retried.id),
                CheckRunRequest(
                    label="screen-1",
                    agent_version_id=retried.base_agent_version_id,
                    scenario_keys=[_named(fix_run, n) for n in (1, 2, 3)],
                    trials=1,
                ),
            )
        rows = {one.dataset_row_id for one in _bound(environment, fix_run)}
        assert len(rows) == 3

        # The first fix's close runs again, late.
        close_fix_run(fix_run.id, AgentFixRun.State.FAILED)

        assert {one.dataset_row_id for one in _bound(environment, fix_run)} == rows
        assert not Row.all_objects.filter(id__in=rows, deleted=True).exists()

    def test_rows_a_failed_cleanup_left_are_dropped_by_the_sweep(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment))
        _base_run(fix_run)
        rows = {one.dataset_row_id for one in _bound(environment, fix_run)}
        with patch.object(agent_fix_runs, "Row") as row:
            row.all_objects.filter.side_effect = OperationalError("gone")
            close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
        assert _bound(environment, fix_run).count() == 3

        counts = sweep_lost_fix_runs()

        assert counts["variation_rows_left"] == 0
        assert not _bound(environment, fix_run).exists()
        assert Row.all_objects.filter(id__in=rows, deleted=True).count() == 3

    def test_newer_clean_fixes_never_keep_the_sweep_from_a_fix_whose_rows_are_left(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment))
        _base_run(fix_run)
        with patch.object(agent_fix_runs, "Row") as row:
            row.all_objects.filter.side_effect = OperationalError("gone")
            close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
        _clean_fix_after(fix_run)

        # One place in the batch, and a newer fix with nothing left bound.
        with patch("simulate.services.agent_fix_sweep._BATCH_LIMIT", 1):
            with patch.object(agent_fix_runs, "Row") as row:
                row.all_objects.filter.side_effect = OperationalError("gone")
                still = sweep_lost_fix_runs()
            counts = sweep_lost_fix_runs()

        # The cleanup that keeps failing is reported, then the next sweep drops its rows.
        assert still["variation_rows_left"] == 1
        assert counts["variation_rows_left"] == 0
        assert not _bound(environment, fix_run).exists()

    def test_closing_epoch_during_enqueue_marks_message_failed_without_scheduling(
        self, source_run, user, builder
    ):
        fix_run = launch_fix_run(
            source_run,
            target_scenario_keys=[PARENT],
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=5.0,
            max_minutes=30,
            user=user,
        )
        real_enqueue = variations.enqueue_message

        # Closes the run on the same connection while the AgentFixRun row lock
        # is held to exercise the post-enqueue state re-check in _ask_builder.
        def close_before_enqueue(*args, **kwargs):
            close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
            return real_enqueue(*args, **kwargs)

        with patch.object(
            variations, "enqueue_message", side_effect=close_before_enqueue
        ):
            step = variations.advance(str(fix_run.id))

        assert step == VariationsStep.ENDED
        assert _command(fix_run).state == HostedHarnessConversationMessage.State.FAILED
        builder.assert_not_called()

    def test_hand_back_for_finished_command_leaves_newer_turn_lease_and_invocation(
        self, environment, fix_run
    ):
        from simulate.models import HostedHarnessConversation
        from simulate.services.harness_versioning.rebuild import hand_back_chat
        from simulate.services.hosted_harness_conversation import enqueue_message

        command = _command(fix_run)
        conversation = command.conversation
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            id=command.id
        ).update(state=HostedHarnessConversationMessage.State.DELIVERED)
        HostedHarnessConversation.no_workspace_objects.filter(
            id=conversation.id
        ).update(
            state=HostedHarnessConversation.State.RESPONDING,
            active_invocation_id="inv-variations",
        )
        _turn_ended(command, sequence=1)

        _, newer_command, _ = enqueue_message(
            environment,
            content="user follow-up turn",
            client_request_id="user-newer-turn",
        )
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            id=newer_command.id
        ).update(state=HostedHarnessConversationMessage.State.DELIVERED)
        newer_lease = _lease(conversation)
        HostedHarnessConversation.no_workspace_objects.filter(
            id=conversation.id
        ).update(
            state=HostedHarnessConversation.State.RESPONDING,
            active_invocation_id="inv-user-newer",
        )

        handed = hand_back_chat(
            str(environment.id),
            command_id=str(command.id),
            invocation_id="inv-variations",
        )

        assert handed is None
        newer_lease.refresh_from_db()
        conversation.refresh_from_db()
        assert newer_lease.state == HostedHarnessConversationLease.State.ACTIVE
        assert conversation.active_invocation_id == "inv-user-newer"
        assert conversation.state == HostedHarnessConversation.State.RESPONDING

    def test_hand_back_ignores_earlier_delivered_user_message_and_turn_started(
        self, environment, user
    ):
        from simulate.models import (
            HostedHarnessConversation,
            HostedHarnessConversationEvent,
        )
        from simulate.services.harness_versioning.rebuild import hand_back_chat
        from simulate.services.hosted_harness_conversation import enqueue_message

        conversation, earlier_command, _ = enqueue_message(
            environment,
            content="earlier user message",
            client_request_id="user-earlier-turn",
        )
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            id=earlier_command.id
        ).update(state=HostedHarnessConversationMessage.State.DELIVERED)
        HostedHarnessConversationEvent.no_workspace_objects.create(
            conversation=conversation,
            sequence=1,
            kind="turn_started",
            emitted_at=timezone.now(),
            payload={"command_message_id": str(earlier_command.id)},
        )

        _, variations_command, _ = enqueue_message(
            environment,
            content="variations turn after earlier delivered message",
            client_request_id="variations-after-earlier",
        )
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            id=variations_command.id
        ).update(state=HostedHarnessConversationMessage.State.DELIVERED)
        active_lease = _lease(conversation)
        HostedHarnessConversation.no_workspace_objects.filter(
            id=conversation.id
        ).update(
            state=HostedHarnessConversation.State.RESPONDING,
            active_invocation_id="inv-variations-current",
        )

        handed = hand_back_chat(
            str(environment.id),
            command_id=str(variations_command.id),
            invocation_id="inv-variations-current",
        )

        assert handed is not None
        active_lease.refresh_from_db()
        assert active_lease.state == HostedHarnessConversationLease.State.EXPIRED

    def test_stopping_epoch_expires_lease_and_stops_sandbox_despite_earlier_delivered_user_command(
        self, environment, source_run, user
    ):
        from simulate.models import HostedHarnessConversation
        from simulate.services.hosted_harness_conversation import enqueue_message

        # Earlier user command was acknowledged (DELIVERED) and started, then
        # left in DELIVERED state (e.g. after a cold settle).
        conversation, earlier_command, _ = enqueue_message(
            environment,
            content="earlier user message",
            client_request_id="user-earlier-delivered",
        )
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            id=earlier_command.id
        ).update(state=HostedHarnessConversationMessage.State.DELIVERED)
        HostedHarnessConversationEvent.no_workspace_objects.create(
            event_id="evt-earlier-turn-started",
            conversation=conversation,
            sequence=1,
            kind="turn_started",
            digest="sha256:" + "a" * 64,
            emitted_at=timezone.now(),
            payload={"command_message_id": str(earlier_command.id)},
        )

        fix_run = launch_fix_run(
            source_run,
            target_scenario_keys=[PARENT],
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=5.0,
            max_minutes=30,
            user=user,
        )
        assert variations.advance(str(fix_run.id)) == VariationsStep.WRITING
        command = _command(fix_run)
        assert command.sequence > earlier_command.sequence
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            id=command.id
        ).update(state=HostedHarnessConversationMessage.State.DELIVERED)
        lease = _lease(conversation)
        HostedHarnessConversation.no_workspace_objects.filter(
            id=conversation.id
        ).update(
            state=HostedHarnessConversation.State.RESPONDING,
            active_invocation_id="inv-variations-active",
        )

        with (
            patch("simulate.tasks.harness_nudges.schedule_sandbox_stop") as stop,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)

        lease.refresh_from_db()
        assert lease.state == HostedHarnessConversationLease.State.EXPIRED
        stop.assert_called_once_with(str(conversation.id), lease.provider_ref)
        assert _command(fix_run).state == HostedHarnessConversationMessage.State.FAILED

    def test_hand_back_ignores_reply_to_answer_and_non_uuid_turn_started(
        self, environment, fix_run
    ):
        import uuid

        from simulate.models import HostedHarnessConversation
        from simulate.services.harness_versioning.rebuild import hand_back_chat

        command = _command(fix_run)
        conversation = command.conversation
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            id=command.id
        ).update(state=HostedHarnessConversationMessage.State.DELIVERED)
        HostedHarnessConversationMessage.no_workspace_objects.create(
            conversation=conversation,
            sequence=command.sequence + 1,
            role=HostedHarnessConversationMessage.Role.USER,
            state=HostedHarnessConversationMessage.State.DELIVERED,
            content="answer to question asked during fix turn",
            reply_to=uuid.uuid4(),
        )
        HostedHarnessConversationEvent.no_workspace_objects.create(
            event_id="evt-non-uuid-turn-started",
            conversation=conversation,
            sequence=1,
            kind="turn_started",
            digest="sha256:" + "b" * 64,
            emitted_at=timezone.now(),
            payload={"command_message_id": "not-a-uuid"},
        )
        active_lease = _lease(conversation)
        HostedHarnessConversation.no_workspace_objects.filter(
            id=conversation.id
        ).update(
            state=HostedHarnessConversation.State.RESPONDING,
            active_invocation_id="inv-variations-reply",
        )

        handed = hand_back_chat(
            str(environment.id),
            command_id=str(command.id),
            invocation_id="inv-variations-reply",
        )

        assert handed is not None
        active_lease.refresh_from_db()
        assert active_lease.state == HostedHarnessConversationLease.State.EXPIRED

    def test_hand_back_leaves_newer_invocation_alone_even_without_turn_completed(
        self, environment, fix_run
    ):
        from simulate.models import HostedHarnessConversation
        from simulate.services.harness_versioning.rebuild import hand_back_chat

        command = _command(fix_run)
        conversation = command.conversation
        newer_lease = _lease(conversation)
        HostedHarnessConversation.no_workspace_objects.filter(
            id=conversation.id
        ).update(
            state=HostedHarnessConversation.State.RESPONDING,
            active_invocation_id="inv-user-newer",
        )

        handed = hand_back_chat(
            str(environment.id),
            command_id=str(command.id),
            invocation_id="inv-variations",
        )

        assert handed is None
        newer_lease.refresh_from_db()
        conversation.refresh_from_db()
        assert newer_lease.state == HostedHarnessConversationLease.State.ACTIVE
        assert conversation.active_invocation_id == "inv-user-newer"


def _clean_fix_after(fix_run):
    """A fix closed after this one, on a private suite of its own, with nothing bound."""
    environment = fix_run.environment
    newer = AgentFixRun.no_workspace_objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        source_run=fix_run.source_run,
        base_agent_version_id=fix_run.base_agent_version_id,
        state=AgentFixRun.State.STOPPED,
        request=fix_run.request,
        finished_at=timezone.now() + timedelta(seconds=1),
    )
    suite = HarnessSuiteVersion.no_workspace_objects.create(
        job=environment,
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        status=VersionStatus.ACTIVE,
        origin=VersionOrigin.FIX,
        hash=f"clean-{newer.id.hex}",
        hash_kind=HashKind.TREE_V1,
        archive_size=0,
        fix_run=newer,
        documents={"variations": {f"{PARENT}-fix{newer.id.hex[:8]}-v1": PARENT}},
    )
    AgentFixRun.no_workspace_objects.filter(id=newer.id).update(suite_version=suite)
    return newer


class TestARunTheEnvironmentMovedOnFrom:
    def test_is_refused_variations_at_launch(self, environment, source_run, user):
        _move_default_suite(environment, user)

        refused = variations_blocker(
            HostedHarnessJob.no_workspace_objects.get(id=source_run.id)
        )

        assert refused.code == "fix_variations_source_moved"

    def test_ends_a_fix_before_the_builder_is_asked(
        self, environment, source_run, user
    ):
        fix_run = launch_fix_run(
            source_run,
            target_scenario_keys=[PARENT],
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=5.0,
            max_minutes=30,
            user=user,
        )
        _move_default_suite(environment, user)

        assert variations.advance(str(fix_run.id)) == VariationsStep.ENDED

        fix_run.refresh_from_db()
        assert fix_run.failure["code"] == "fix_variations_source_moved"
        assert not HostedHarnessConversationMessage.no_workspace_objects.filter(
            client_request_id=f"fix-{fix_run.id}-variations"
        ).exists()

    def test_refuses_a_retry_that_would_ask_the_builder_again(
        self, environment, fix_run, user
    ):
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={"code": "fix_variations_timeout", "message": "m"},
        )
        _move_default_suite(environment, user)

        with pytest.raises(HostedHarnessError) as refused:
            retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=fix_run.id), user=user
            )

        assert refused.value.code == "fix_variations_source_moved"

    def test_ends_a_fix_whose_environment_moved_while_the_builder_wrote(
        self, environment, fix_run, storage, user
    ):
        body = _builder_save(environment)
        _move_default_suite(environment, user)

        with TestCase.captureOnCommitCallbacks(execute=True):
            _land(fix_run, storage, body)

        fix_run.refresh_from_db()
        assert (fix_run.state, fix_run.suite_version_id) == (
            AgentFixRun.State.FAILED,
            None,
        )
        assert fix_run.failure["code"] == "fix_variations_source_moved"

    def test_ends_a_fix_whose_run_was_deleted_while_the_builder_wrote(
        self, environment, fix_run, storage
    ):
        body = _builder_save(environment)
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(source_run=None)

        with TestCase.captureOnCommitCallbacks(execute=True):
            _land(fix_run, storage, body)

        fix_run.refresh_from_db()
        assert (fix_run.state, fix_run.suite_version_id) == (
            AgentFixRun.State.FAILED,
            None,
        )
        assert fix_run.failure["code"] == "fix_variations_failed"
        assert (
            "the run this epoch started from was deleted"
            in (fix_run.failure["message"])
        )


def _open_draft(environment, piece):
    """Unsaved changes to one piece of the environment, on its current version."""
    environment.refresh_from_db()
    model = HarnessEnvironmentVersion if piece == "environment" else HarnessSuiteVersion
    return model.no_workspace_objects.create(
        job=environment,
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        status="draft",
        origin="manual",
        hash="sha256:" + "d" * 64,
        archive_object_key=f"drafts/{piece}.tar.gz",
        archive_sha256="0" * 64,
        archive_size=1,
        parent=getattr(environment, f"{piece}_version"),
    )


class TestUnsavedChanges:
    """The builder writes the variations in its chat's workspace, which holds unsaved
    changes: the variations must come from the run's cases and setup only."""

    @pytest.mark.parametrize(
        "pieces, words",
        [
            (["suite"], "scenario"),
            (["environment"], "setup"),
            (["suite", "environment"], "scenario and setup"),
        ],
    )
    def test_are_refused_variations_at_launch(
        self, environment, source_run, pieces, words
    ):
        for piece in pieces:
            _open_draft(environment, piece)

        refused = variations_blocker(
            HostedHarnessJob.no_workspace_objects.get(id=source_run.id)
        )

        assert (refused.code, refused.status_code) == ("fix_draft_open", 409)
        assert refused.message == (
            f"This environment has unsaved {words} changes. Save or discard them,"
            " then run Epoch."
        )

    def test_made_after_the_launch_end_the_fix_before_the_builder_is_asked(
        self, environment, source_run, user
    ):
        fix_run = launch_fix_run(
            source_run,
            target_scenario_keys=[PARENT],
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=5.0,
            max_minutes=30,
            user=user,
        )
        _open_draft(environment, "environment")

        assert variations.advance(str(fix_run.id)) == VariationsStep.ENDED

        fix_run.refresh_from_db()
        assert fix_run.failure["code"] == "fix_variations_draft_open"
        assert not HostedHarnessConversationMessage.no_workspace_objects.filter(
            client_request_id=f"fix-{fix_run.id}-variations"
        ).exists()

    def test_made_while_the_message_waits_withdraw_it(self, environment, fix_run):
        _open_draft(environment, "suite")

        assert variations.advance(str(fix_run.id)) == VariationsStep.ENDED

        fix_run.refresh_from_db()
        assert fix_run.failure["code"] == "fix_variations_draft_open"
        assert _command(fix_run).state == HostedHarnessConversationMessage.State.FAILED

    def test_in_the_builder_s_workspace_keep_its_save_from_landing(
        self, environment, fix_run, storage
    ):
        command = _command(fix_run)
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            id=command.id
        ).update(state=HostedHarnessConversationMessage.State.DELIVERED)
        # The sandbox took the message and composed its workspace over a setup draft.
        draft = _open_draft(environment, "environment")
        drafts.compose_workspace(environment, command.conversation)
        draft.delete()

        with TestCase.captureOnCommitCallbacks(execute=True):
            _land(fix_run, storage, _builder_save(environment))

        fix_run.refresh_from_db()
        assert (fix_run.state, fix_run.suite_version_id) == (
            AgentFixRun.State.FAILED,
            None,
        )
        assert fix_run.failure["code"] == "fix_variations_draft_open"


class TestACaseWithoutVariations:
    @pytest.fixture
    def source_run(self, environment):
        """Both scenarios failed "refunded"."""
        run = _run(environment)
        _receipts(run, {key: {"refunded": False} for key in KEYS})
        return run

    @pytest.fixture
    def fix_run(self, source_run, user):
        fix_run = launch_fix_run(
            source_run,
            target_scenario_keys=list(KEYS),
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=5.0,
            max_minutes=30,
            user=user,
        )
        assert variations.advance(str(fix_run.id)) == VariationsStep.WRITING
        fix_run.refresh_from_db()
        return fix_run

    def test_is_counted_and_the_fix_goes_on_with_the_others(
        self, environment, fix_run, storage
    ):
        # Variations of the first case only.
        _land(fix_run, storage, _builder_save(environment))
        names = [_named(fix_run, n) for n in (1, 2, 3)]
        assert _private(fix_run).summary == (
            "3 variations of 1 of 2 failing cases, for an epoch"
        )
        _finish(_base_run(fix_run), failed=names)

        assert variations.advance(str(fix_run.id)) == VariationsStep.DONE

        fix_run.refresh_from_db()
        assert fix_run.request["target_scenario_keys"] == [*KEYS, *names]

    def test_names_it_in_the_reason_when_too_few_failed(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment))
        _finish(_base_run(fix_run), failed=[_named(fix_run, 1)])

        assert variations.advance(str(fix_run.id)) == VariationsStep.ENDED

        fix_run.refresh_from_db()
        assert fix_run.state == AgentFixRun.State.TOO_FEW_CASES
        assert fix_run.failure["message"] == (
            "The run had 2 failing cases (1 of them got no usable variation). The"
            " builder wrote 3 variations of them, and 1 failed on the current version:"
            " 3 failing cases, and an epoch needs 4."
        )


class TestVariationsProgress:
    def test_returns_none_once_step_moves_past_variations_or_ends(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment))
        _finish(_base_run(fix_run), failed=[_named(fix_run, 1)])
        assert variations.advance(str(fix_run.id)) == VariationsStep.ENDED
        fix_run.refresh_from_db()
        assert fix_run.state == AgentFixRun.State.TOO_FEW_CASES
        assert variations_progress(fix_run) is None

        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            state=AgentFixRun.State.RUNNING, step=FixStep.SEARCH
        )
        fix_run.refresh_from_db()
        assert variations_progress(fix_run) is None

    def test_counts_bounded_submit_scenario_events_and_elapsed_during_writing(
        self, fix_run
    ):
        # Before turn_started: writing phase has 0 drafted and counts elapsed from start.
        early = timezone.now() - timedelta(minutes=2)
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(started_at=early)
        fix_run.refresh_from_db()
        initial = variations_progress(fix_run)
        assert initial is not None
        assert initial.phase == "writing"
        assert initial.target_count == 6
        assert initial.submitted_count == 0
        assert initial.written_count == 0
        assert initial.check_total == 0
        assert initial.checked_count == 0
        assert initial.elapsed_seconds >= 115

        command = _command(fix_run)
        conv = command.conversation
        turn_at = timezone.now() - timedelta(seconds=185)
        events = [
            # Prior turn event must be excluded by start sequence boundary.
            (
                1,
                "tool_started",
                {"tool": "submit_scenario"},
                turn_at - timedelta(minutes=5),
            ),
            # Variations turn begins at sequence 5.
            (5, "turn_started", {"command_message_id": str(command.id)}, turn_at),
            (6, "tool_started", {"tool": "read_file"}, turn_at + timedelta(seconds=5)),
            (
                7,
                "tool_started",
                {"tool": "submit_scenario"},
                turn_at + timedelta(seconds=10),
            ),
            (
                8,
                "tool_started",
                {"tool": "submit_scenario"},
                turn_at + timedelta(seconds=20),
            ),
            # Turn boundary closes counting before sequence 12.
            (
                10,
                "turn_completed",
                {"command_message_id": str(command.id), "outcome": "success"},
                turn_at + timedelta(seconds=30),
            ),
            (
                12,
                "tool_started",
                {"tool": "submit_scenario"},
                turn_at + timedelta(seconds=40),
            ),
        ]
        for seq, kind, payload, emitted_at in events:
            HostedHarnessConversationEvent.no_workspace_objects.create(
                event_id=f"var-prog-{fix_run.id}-{seq}",
                conversation=conv,
                sequence=seq,
                kind=kind,
                payload=payload,
                digest="sha256:" + f"{seq:064d}",
                emitted_at=emitted_at,
            )

        during = variations_progress(fix_run)
        assert during is not None
        assert during.phase == "writing"
        assert during.target_count == 6
        assert during.submitted_count == 2
        assert 180 <= during.elapsed_seconds <= 200

    def test_clamps_submitted_count_to_target_count_on_retries(self, fix_run):
        command = _command(fix_run)
        conv = command.conversation
        turn_at = timezone.now() - timedelta(seconds=30)
        HostedHarnessConversationEvent.no_workspace_objects.create(
            event_id=f"var-clamp-{fix_run.id}-start",
            conversation=conv,
            sequence=1,
            kind="turn_started",
            payload={"command_message_id": str(command.id)},
            digest="sha256:" + f"{1:064d}",
            emitted_at=turn_at,
        )
        for seq in range(2, 10):
            HostedHarnessConversationEvent.no_workspace_objects.create(
                event_id=f"var-clamp-{fix_run.id}-tool-{seq}",
                conversation=conv,
                sequence=seq,
                kind="tool_started",
                payload={"tool": "submit_scenario"},
                digest="sha256:" + f"{seq:064d}",
                emitted_at=turn_at + timedelta(seconds=seq),
            )
        progress = variations_progress(fix_run)
        assert progress is not None
        assert progress.target_count == 6
        assert progress.submitted_count == 6

    def test_tracks_checking_progress_and_handles_deleted_source_run(
        self, environment, fix_run, storage
    ):
        _land(fix_run, storage, _builder_save(environment))
        check_run = _base_run(fix_run)
        fix_run.refresh_from_db()

        before = variations_progress(fix_run)
        assert before is not None
        assert before.phase == "checking"
        assert before.target_count == 6
        assert before.written_count == 3
        assert before.submitted_count == 0
        assert before.check_total == check_run.scenario_count
        assert before.checked_count == 0

        execs = list(
            HostedHarnessExecution.no_workspace_objects.filter(job=check_run)
            .select_related("call_execution")
            .order_by("id")
        )
        assert len(execs) >= 2
        CallExecution.objects.filter(id=execs[0].call_execution_id).update(
            status=CallExecution.CallStatus.COMPLETED
        )
        CallExecution.objects.filter(id=execs[1].call_execution_id).update(
            status=CallExecution.CallStatus.FAILED
        )

        mid = variations_progress(fix_run)
        assert mid is not None
        assert mid.phase == "checking"
        assert mid.checked_count == 2
        assert mid.check_total == check_run.scenario_count

        # Deleting source_run must fall back to original target count without failing.
        HostedHarnessJob.no_workspace_objects.filter(id=fix_run.source_run_id).update(
            deleted=True
        )
        preloaded = preload_variations_progress(
            [AgentFixRun.no_workspace_objects.get(id=fix_run.id)]
        )
        after_delete = preloaded[fix_run.id]
        assert after_delete is not None
        assert after_delete.target_count == 6
        assert after_delete.checked_count == 2


def test_budget_stops_variations_before_starting_the_engine(fix_run):
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(spent_usd=5)

    assert variations.advance(str(fix_run.id)) == VariationsStep.ENDED

    fix_run.refresh_from_db()
    assert fix_run.state == AgentFixRun.State.OUT_OF_BUDGET
    assert fix_run.failure["code"] == "fix_budget_exhausted"
    assert fix_run.sandbox_attempt == 0
    assert variations.advance(str(fix_run.id)) == VariationsStep.ENDED


class TestDynamicOversamplingFlow:
    """End-to-end variation lifecycle at the real floor of 12 across n=3,4,5,6 failing cases:
    launch options -> launch -> builder prompt -> landing/parser cap -> progress target_count
    -> variation check run -> settling with realistic partial reproduction rates."""

    def _suite_env(self, user, workspace, storage, count):
        from simulate.services.harness_versioning.versions import record_authoring

        names = [f"case-{idx}" for idx in range(1, count + 1)]
        documents = [_scenario(name, sub_goals=["refunded"]) for name in names]
        body = _authoring(
            names,
            **{
                "scenarios.json": json.dumps(documents),
                **{
                    f"scenarios/{one['name']}/scenario.json": json.dumps(one)
                    for one in documents
                },
            },
        )
        env = _environment(user, workspace, f"oversample-env-{count}", storage)
        record_authoring(env, body, origin="manual", user=user)
        env.refresh_from_db()
        prove_pair(env)
        return env, names

    def _builder_save_multi(self, env, parents, numbers):
        files = archives.compose(
            drafts.piece_files(env, "environment", env.environment_version),
            drafts.piece_files(env, "suite", env.suite_version),
        )
        documents = json.loads(files["scenarios.json"])
        for parent in parents:
            for n in numbers:
                written = f"{parent}-var{n}"
                document = {
                    "name": written,
                    "scenario_key": written,
                    "folder": f"scenarios/{written}",
                    "instruction": f"variation {n} of {parent}",
                    "tests": "t",
                    "sub_goals": ["refunded"],
                }
                documents.append(document)
                files[f"scenarios/{written}/scenario.json"] = json.dumps(
                    document
                ).encode()
                files[f"scenarios/{written}/ready.py"] = (
                    b"def ready(world):\n    return 1\n"
                )
        files["scenarios.json"] = json.dumps(documents).encode()
        return archives.pack_archive(files)

    def test_refuses_two_failing_cases_even_with_oversampling(
        self, user, workspace, storage, settings
    ):
        from simulate.selectors.agent_fix import launch_options

        settings.AGENT_FIX_MIN_FAILING_CASES = 12
        env, names = self._suite_env(user, workspace, storage, 3)
        run = _run(env, keys=names)
        _receipts(
            run,
            {
                names[0]: {"refunded": False},
                names[1]: {"refunded": False},
                names[2]: {"refunded": True},
            },
        )
        options = launch_options(run)
        assert options.limits.scenarios_min == 3
        assert options.limits.variations_per_case == 3
        assert options.limits.variations_per_case_max == 6
        assert options.limits.verified_cases_min == 6

        with pytest.raises(HostedHarnessError) as refused:
            launch_fix_run(
                run,
                target_scenario_keys=names[:2],
                surfaces=[Surface.PROMPT],
                locked_paths=[],
                budget_usd=5.0,
                max_minutes=30,
                user=user,
            )
        assert refused.value.code == "fix_targets_too_few"

    @pytest.mark.parametrize(
        ("failing_count", "expected_per_case", "needed_var_failures"),
        [
            # n=3: 6 each (18 written), 9/18 = 50% repro clears 12
            (3, 6, 9),
            # n=4: 5 each (20 written), 8/20 = 40% repro clears 12
            (4, 5, 8),
            # n=5: 4 each (20 written), 7/20 = 35% repro clears 12 (solves 0650998f)
            (5, 4, 7),
            # n=6: 3 each (18 written), 6/18 = 33.3% repro clears 12 (unchanged)
            (6, 3, 6),
        ],
    )
    def test_full_variation_lifecycle_oversamples_and_settles(
        self,
        user,
        workspace,
        storage,
        settings,
        failing_count,
        expected_per_case,
        needed_var_failures,
    ):
        from simulate.selectors.agent_fix import launch_options

        settings.AGENT_FIX_MIN_FAILING_CASES = 12
        total_suite = failing_count + 2
        env, names = self._suite_env(user, workspace, storage, total_suite)
        failing_keys = names[:failing_count]
        passing_keys = names[failing_count:]
        run = _run(env, keys=names)
        _receipts(
            run,
            {
                **{key: {"refunded": False} for key in failing_keys},
                **{key: {"refunded": True} for key in passing_keys},
            },
        )
        expected_total_vars = failing_count * expected_per_case

        # 1. Launch options expose limits and pass total_suite + oversampled variations to default_max_minutes.
        with patch(
            "simulate.selectors.agent_fix.default_max_minutes",
            side_effect=lambda cases: cases,
        ):
            options = launch_options(run)
        assert options.limits.scenarios_min == 3
        assert options.limits.cases_min == 12
        assert options.limits.variations_per_case == 3
        assert options.limits.variations_per_case_max == 6
        assert options.limits.verified_cases_min == 6
        assert options.defaults.max_minutes == total_suite + expected_total_vars

        # 2. Launch Epoch locks variations_per_case and passes total_suite + oversampled variations to default_max_minutes.
        with patch(
            "simulate.services.agent_fix_runs.default_max_minutes",
            side_effect=lambda cases: cases,
        ):
            fix_run = launch_fix_run(
                run,
                target_scenario_keys=failing_keys,
                surfaces=[Surface.PROMPT],
                locked_paths=[],
                budget_usd=10.0,
                max_minutes=None,
                user=user,
            )
        assert fix_run.request["max_minutes"] == total_suite + expected_total_vars
        assert fix_run.request["variations_pending"] is True
        assert fix_run.request["variations_per_case"] == expected_per_case

        # 3. Advance to writing: prompt asks for expected_per_case variations per parent.
        assert variations.advance(str(fix_run.id)) == VariationsStep.WRITING
        fix_run.refresh_from_db()
        command = _command(fix_run)
        assert (
            f"Add {expected_total_vars} new scenarios: {expected_per_case} variations"
            f" of each of the {failing_count} scenarios" in command.content
        )
        expected_keys = ", ".join(
            f"<parent key>-var{n}" for n in range(1, expected_per_case + 1)
        )
        assert f"- Key: {expected_keys}." in command.content
        assert f"<parent key>-var{expected_per_case + 1}" not in command.content

        # 4. Writing-phase progress reports dynamic target_count.
        writing_progress = variations_progress(fix_run)
        assert writing_progress is not None
        assert writing_progress.phase == "writing"
        assert writing_progress.target_count == expected_total_vars

        # 5. Builder writes 1..(expected_per_case + 1); parser keeps 1..expected_per_case only.
        body = self._builder_save_multi(
            env, failing_keys, range(1, expected_per_case + 2)
        )
        _land(fix_run, storage, body)
        private = _private(fix_run)
        landed = private.documents["variations"]
        assert len(landed) == expected_total_vars
        tag = fix_run.id.hex[:8]
        for parent in failing_keys:
            for n in range(1, expected_per_case + 1):
                assert landed[f"{parent}-fix{tag}-v{n}"] == parent
            assert f"{parent}-fix{tag}-v{expected_per_case + 1}" not in landed

        # 6. Check run starts with all failing parents + all oversampled variations.
        check_run = _base_run(fix_run)
        fix_run.refresh_from_db()
        assert check_run.scenario_count == failing_count + expected_total_vars
        checking_progress = variations_progress(fix_run)
        assert checking_progress is not None
        assert checking_progress.phase == "checking"
        assert checking_progress.target_count == expected_total_vars
        assert checking_progress.written_count == expected_total_vars
        assert checking_progress.check_total == failing_count + expected_total_vars

        # 7. Check run finishes with only needed_var_failures variations failing; settles DONE!
        landed_keys = list(landed)
        failed_vars = set(landed_keys[:needed_var_failures])
        _receipts(
            check_run,
            {
                key: {"refunded": not (key in failing_keys or key in failed_vars)}
                for key in check_run.payload["metadata"]["selected_scenario_keys"]
            },
        )
        HostedHarnessJob.no_workspace_objects.filter(id=check_run.id).update(
            state="completed"
        )
        assert variations.advance(str(fix_run.id)) == VariationsStep.DONE
        fix_run.refresh_from_db()
        settled = FixRequest.model_validate(fix_run.request)
        assert settled.variations_pending is False
        assert len(settled.target_scenario_keys) == 12
        assert len(settled.variation_parents) == needed_var_failures

    def test_pre_deploy_request_without_variations_per_case_stays_at_three(
        self, user, workspace, storage, settings
    ):
        """A fix launched before oversampling (no variations_per_case in request) keeps
        base 3 per case across prompt, progress, minutes, and landing even at n=5/floor=12."""
        settings.AGENT_FIX_MIN_FAILING_CASES = 12
        env, names = self._suite_env(user, workspace, storage, 6)
        failing_keys = names[:5]
        run = _run(env, keys=names)
        _receipts(
            run,
            {
                **{key: {"refunded": False} for key in failing_keys},
                names[5]: {"refunded": True},
            },
        )
        fix_run = launch_fix_run(
            run,
            target_scenario_keys=failing_keys,
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=10.0,
            max_minutes=180,
            user=user,
        )
        # Simulate a pre-deploy FixRequest row that has no variations_per_case key.
        legacy_request = {
            k: v for k, v in fix_run.request.items() if k != "variations_per_case"
        }
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            request=legacy_request
        )
        fix_run.refresh_from_db()

        assert variations.advance(str(fix_run.id)) == VariationsStep.WRITING
        fix_run.refresh_from_db()
        command = _command(fix_run)
        assert "Add 15 new scenarios: 3 variations of each of the 5 scenarios" in (
            command.content
        )
        progress = variations_progress(fix_run)
        assert progress is not None
        assert progress.target_count == 15

        body = self._builder_save_multi(env, failing_keys, range(1, 5))
        _land(fix_run, storage, body)
        assert len(_private(fix_run).documents["variations"]) == 15
