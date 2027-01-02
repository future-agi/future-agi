"""Callers of get_file_from_s3 scope knowledge base lookups to the caller's org."""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.fi_utils.exceptions import KnowledgeBaseNotReadError
from ee.agenthub.deterministic_agent.deterministic_agent import DeterministicAgent
from ee.agenthub.eval_orchestrator.orchestrator import EvalConfig, EvalOrchestrator
from ee.agenthub.text_eval_agent.eval_text_llm import EvalTextLLM
from ee.evals.futureagi.eval_deterministic.evaluator import DeterministicEvaluator
from evaluations.engine.instance import create_eval_instance
from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.develop_dataset import Files, KnowledgeBaseFile
from model_hub.models.evals_metric import EvalTemplate
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.settings.settings import UPLOAD_BUCKET_NAME

pytestmark = pytest.mark.django_db


def _finished_file(kb, name):
    """A file that is completely read in, and its key in the storage."""
    file = Files.objects.create(name=name, status=StatusType.COMPLETED.value)
    kb.files.add(file)
    return f"knowledge-base/{kb.pk}/{file.pk}.{name.rsplit('.', 1)[1]}"


def _storage_client_for(kb):
    client = Mock()
    client.bucket_exists.return_value = True
    client.list_objects.return_value = [
        SimpleNamespace(object_name=_finished_file(kb, "secret.pdf")),
    ]
    return client


@pytest.fixture
def org_kbs():
    clear_workspace_context()
    org_a = Organization.objects.create(name="Caller Scope Org A")
    org_b = Organization.objects.create(name="Caller Scope Org B")

    user_a = User.objects.create_user(
        email=f"caller-a-{uuid.uuid4().hex[:8]}@example.test",
        name="Caller A",
        organization=org_a,
    )
    user_b = User.objects.create_user(
        email=f"caller-b-{uuid.uuid4().hex[:8]}@example.test",
        name="Caller B",
        organization=org_b,
    )

    ws_a = Workspace.objects.create(
        name="Caller WS A",
        organization=org_a,
        is_default=True,
        is_active=True,
        created_by=user_a,
    )
    ws_b = Workspace.objects.create(
        name="Caller WS B",
        organization=org_b,
        is_default=True,
        is_active=True,
        created_by=user_b,
    )

    kb_a = KnowledgeBaseFile.no_workspace_objects.create(
        name="Caller KB A",
        organization=org_a,
        workspace=ws_a,
        status=StatusType.COMPLETED.value,
        created_by="Test User",
    )
    kb_b = KnowledgeBaseFile.no_workspace_objects.create(
        name="Caller KB B",
        organization=org_b,
        workspace=ws_b,
        status=StatusType.COMPLETED.value,
        created_by="Test User",
    )

    yield SimpleNamespace(
        org_a=org_a,
        org_b=org_b,
        ws_a=ws_a,
        ws_b=ws_b,
        kb_a=kb_a,
        kb_b=kb_b,
    )
    clear_workspace_context()


def test_deterministic_agent_blocks_foreign_org_kb_in_config_and_inputs(org_kbs):
    foreign_url = f"https://storage.test/knowledge-base/{org_kbs.kb_b.id}/secret.pdf"
    own_url = f"https://storage.test/knowledge-base/{org_kbs.kb_a.id}/secret.pdf"

    foreign_client = _storage_client_for(org_kbs.kb_b)
    with (
        patch("tfc.utils.storage.get_storage_client", return_value=foreign_client),
        patch("tfc.utils.storage.get_presigned_object_url", return_value=foreign_url),
    ):
        agent = DeterministicAgent(
            model_name="turing_large",
            knowledge_base_id=str(org_kbs.kb_b.id),
            organization_id=str(org_kbs.org_a.id),
            workspace_id=str(org_kbs.ws_a.id),
        )
        content, _ = agent._get_prompt(
            {
                "inputs": [str(org_kbs.kb_b.id)],
                "input_type": [],
                "rule_prompt": "Check {{variable_1}}",
            }
        )

    assert foreign_url not in str(content)
    foreign_client.list_objects.assert_not_called()

    # An agent without organization_id also fails closed.
    own_client = _storage_client_for(org_kbs.kb_a)
    with (
        patch("tfc.utils.storage.get_storage_client", return_value=own_client),
        patch("tfc.utils.storage.get_presigned_object_url", return_value=own_url),
    ):
        unscoped = DeterministicAgent(
            model_name="turing_large",
            knowledge_base_id=str(org_kbs.kb_a.id),
        )
        assert unscoped._get_kb_blocks(str(org_kbs.kb_a.id)) == []
        own_client.list_objects.assert_not_called()

        scoped = DeterministicAgent(
            model_name="turing_large",
            knowledge_base_id=str(org_kbs.kb_a.id),
            organization_id=str(org_kbs.org_a.id),
            workspace_id=str(org_kbs.ws_a.id),
        )
        blocks = scoped._get_kb_blocks(str(org_kbs.kb_a.id))

    assert len(blocks) == 1
    assert blocks[0]["file"]["file_id"] == own_url
    own_client.list_objects.assert_called_once()


def test_deterministic_agent_hands_models_signed_kb_urls_once_per_file(org_kbs):
    kb_id = str(org_kbs.kb_a.id)
    key = _finished_file(org_kbs.kb_a, "notes.txt")
    client = Mock()
    client.bucket_exists.return_value = True
    client.list_objects.return_value = [SimpleNamespace(object_name=key)]

    # Every signing returns a different URL that carries no file extension, so
    # the block's identity and format can only come from the object key.
    signed_urls = []

    def sign(bucket_name, object_key, *, expires):
        url = f"https://storage.test/signed/{len(signed_urls)}?X-Amz-Signature=s"
        signed_urls.append(url)
        return url

    with (
        patch("tfc.utils.storage.get_storage_client", return_value=client),
        patch(
            "tfc.utils.storage.get_presigned_object_url", side_effect=sign
        ) as presign,
        patch("tfc.utils.storage.get_object_url") as plain_url,
    ):
        agent = DeterministicAgent(
            model_name="turing_large",
            knowledge_base_id=kb_id,
            organization_id=str(org_kbs.org_a.id),
            workspace_id=str(org_kbs.ws_a.id),
        )
        # The same KB is both a variable and the evaluator-level KB, so its
        # file is listed twice.
        content, _ = agent._get_prompt(
            {
                "inputs": [kb_id],
                "input_type": ["knowledge_base"],
                "rule_prompt": "Check {{variable_1}}",
            }
        )

    assert client.list_objects.call_count == 2
    presign.assert_any_call(UPLOAD_BUCKET_NAME, key, expires=timedelta(hours=1))
    plain_url.assert_not_called()

    file_blocks = [block for block in content if block.get("type") == "file"]
    assert len(file_blocks) == 1
    assert file_blocks[0]["file"]["file_id"] in signed_urls
    assert file_blocks[0]["file"]["format"] == "text/plain"


def test_deterministic_evaluator_propagates_org_scope_from_engine(org_kbs):
    det_cfg = {"eval_type_id": "DeterministicEvaluator", "required_keys": ["input"]}
    template = EvalTemplate.no_workspace_objects.create(
        name=f"det-eval-scope-{uuid.uuid4().hex[:8]}",
        owner=OwnerChoices.SYSTEM.value,
        eval_type="llm",
        config=det_cfg,
        criteria="Check {{input}}",
        choices=["yes", "no"],
    )

    foreign_url = f"https://storage.test/knowledge-base/{org_kbs.kb_b.id}/secret.pdf"
    own_url = f"https://storage.test/knowledge-base/{org_kbs.kb_a.id}/secret.pdf"

    asked = []

    def run_with_kb(kb, url):
        captured = asked
        client = _storage_client_for(kb)

        def fake_call_llm(self, messages, model=None, stage="", **kwargs):
            captured.append(messages)
            if stage == "planning":
                return "Plan."
            if stage == "analysis":
                return "Category: yes"
            return '{"choices": ["yes"], "explanation": "ok"}'

        with (
            patch.object(LLM, "_init_client"),
            patch.object(DeterministicAgent, "_call_llm", fake_call_llm),
            patch("tfc.utils.storage.get_storage_client", return_value=client),
            patch("tfc.utils.storage.get_presigned_object_url", return_value=url),
        ):
            evaluator, _ = create_eval_instance(
                DeterministicEvaluator,
                template,
                model="turing_large",
                kb_id=str(kb.pk),
                organization_id=str(org_kbs.org_a.id),
                workspace_id=str(org_kbs.ws_a.id),
                is_futureagi=True,
            )
            evaluator._evaluate(input="hello")
        return captured, client

    # A base of another organization is no document: no model is asked.
    with pytest.raises(KnowledgeBaseNotReadError):
        run_with_kb(org_kbs.kb_b, foreign_url)
    assert asked == []

    own_messages, own_client = run_with_kb(org_kbs.kb_a, own_url)
    assert own_url in str(own_messages)
    own_client.list_objects.assert_called_once()


@pytest.mark.parametrize("found", [True, False], ids=["rows", "nothing"])
def test_a_deterministic_judge_without_files_gets_the_passages(org_kbs, found):
    """A base that was filled from a dataset has rows and no file."""
    from evaluations.engine.knowledge import RunKnowledge
    from model_hub.services.knowledge_base_search import Contents, Found, Passage

    knowledge = RunKnowledge(
        [str(org_kbs.kb_a.pk)], str(org_kbs.org_a.pk), str(org_kbs.ws_a.pk)
    )
    passages = [Passage("Discount < 5%", 0.4, "row", is_row=True)] if found else []
    client = Mock()
    client.bucket_exists.return_value = True
    client.list_objects.return_value = []
    with (
        patch("tfc.utils.storage.get_storage_client", return_value=client),
        patch(
            "model_hub.services.knowledge_base_search.closest_passages",
            return_value=Found(passages, Contents(may_hold_rows=True)),
        ) as search,
    ):
        agent = DeterministicAgent(
            model_name="turing_large",
            organization_id=str(org_kbs.org_a.id),
            workspace_id=str(org_kbs.ws_a.id),
            knowledge=knowledge,
        )
        asked = {
            "inputs": ["We give six percent."],
            "input_type": ["text"],
            "rule_prompt": "Check {{variable_1}}",
        }
        if not found:
            with pytest.raises(KnowledgeBaseNotReadError):
                agent._get_prompt(asked)
            return
        content, _ = agent._get_prompt(asked)

    assert search.call_args_list[0].args[1] == "We give six percent."
    assert "Discount < 5%" in str(content)
    knowledge.require_read()


def test_storage_hands_over_only_finished_files(org_kbs):
    from tfc.utils.storage import get_file_from_s3

    kb = org_kbs.kb_a
    ready = _finished_file(kb, "ready.pdf")
    keys = [ready, f"knowledge-base/{kb.pk}/{uuid.uuid4()}.pdf"]
    for state in (StatusType.PROCESSING, StatusType.FAILED, StatusType.DELETING):
        key = _finished_file(kb, f"{state.value}.pdf")
        Files.objects.filter(name=f"{state.value}.pdf").update(status=state.value)
        keys.append(key)
    with (
        patch("tfc.utils.storage.list_kb_object_keys", return_value=keys),
        patch("tfc.utils.storage.kb_file_url", side_effect=lambda key: key),
    ):
        handed_over = get_file_from_s3(
            str(kb.pk),
            organization_id=str(org_kbs.org_a.pk),
            workspace_id=str(org_kbs.ws_a.pk),
        )

    assert handed_over == [(ready, ready)]


def test_eval_text_llm_skips_storage_and_indexer_for_foreign_org_kb(org_kbs):
    fake_llm = Mock()
    fake_llm._get_completion_content.return_value = "score"
    chat_history = {"input": "question", "output": "answer"}

    # Patch get_file_from_s3 to raise so removing the ownership pre-check in
    # EvalTextLLM triggers the KBIndexer fallback and fails this test.
    indexer = Mock()
    indexer.get_data_subset_kb_id.return_value = []
    with (
        capture_logs() as logs,
        patch(
            "ee.agenthub.text_eval_agent.eval_text_llm.get_file_from_s3",
            side_effect=ValueError("storage unavailable"),
        ) as get_files,
        patch("model_hub.utils.kb_indexer.KBIndexer", return_value=indexer) as idx,
    ):
        agent = EvalTextLLM(
            llm=fake_llm,
            knowledge_base_id=str(org_kbs.kb_b.id),
            organization_id=str(org_kbs.org_a.id),
            workspace_id=str(org_kbs.ws_a.id),
        )
        agent.generate_cot_response("Evaluate", chat_history, "Plan", [])

        unscoped = EvalTextLLM(
            llm=fake_llm,
            knowledge_base_id=str(org_kbs.kb_a.id),
        )
        unscoped.generate_cot_response("Evaluate", chat_history, "Plan", [])

    get_files.assert_not_called()
    idx.assert_not_called()
    indexer.get_data_subset_kb_id.assert_not_called()

    warnings = [
        entry for entry in logs if entry["event"] == "knowledge_base_scope_unresolved"
    ]
    assert warnings == [
        {
            "event": "knowledge_base_scope_unresolved",
            "log_level": "warning",
            "kb_id": str(org_kbs.kb_b.id),
            "has_org": True,
        },
        {
            "event": "knowledge_base_scope_unresolved",
            "log_level": "warning",
            "kb_id": str(org_kbs.kb_a.id),
            "has_org": False,
        },
    ]

    # Owned KB falls back to KBIndexer with the owned id when S3 listing fails.
    indexer.get_data_subset_kb_id.return_value = [{"chunk_text": "five days"}]
    with (
        patch(
            "ee.agenthub.text_eval_agent.eval_text_llm.get_file_from_s3",
            side_effect=ValueError("storage unavailable"),
        ) as own_get_files,
        patch("model_hub.utils.kb_indexer.KBIndexer", return_value=indexer) as idx2,
    ):
        owned_fallback = EvalTextLLM(
            llm=fake_llm,
            knowledge_base_id=str(org_kbs.kb_a.id),
            organization_id=str(org_kbs.org_a.id),
            workspace_id=str(org_kbs.ws_a.id),
        )
        owned_fallback.generate_cot_response("Evaluate", chat_history, "Plan", [])

    own_get_files.assert_called_once()
    idx2.assert_called_once_with()
    indexer.get_data_subset_kb_id.assert_called_once()
    _, fallback_kb_id = indexer.get_data_subset_kb_id.call_args[0]
    assert fallback_kb_id == str(org_kbs.kb_a.id)
    assert "five days" in str(fake_llm._get_completion_content.call_args)

    # Owned KB proceeds to list the organization's KB prefix when S3 succeeds.
    own_client = Mock()
    own_client.bucket_exists.return_value = True
    own_client.list_objects.return_value = []
    with patch("tfc.utils.storage.get_storage_client", return_value=own_client):
        owned = EvalTextLLM(
            llm=fake_llm,
            knowledge_base_id=str(org_kbs.kb_a.id),
            organization_id=str(org_kbs.org_a.id),
            workspace_id=str(org_kbs.ws_a.id),
        )
        owned.generate_cot_response("Evaluate", chat_history, "Plan", [])

    own_client.list_objects.assert_called_once()
    _, call_kwargs = own_client.list_objects.call_args
    assert call_kwargs["prefix"] == f"knowledge-base/{org_kbs.kb_a.id}/"


@pytest.mark.parametrize(
    ("found", "told"),
    [([], "KB_WITHOUT_TEXT"), (ConnectionError("store"), "KB_NOT_SEARCHED")],
)
def test_eval_text_llm_gives_no_verdict_on_a_base_it_could_not_read(
    org_kbs, found, told
):
    from agentic_eval.core_evals.fi_utils import exceptions

    indexer = Mock()
    indexer.get_data_subset_kb_id.side_effect = [found]
    with (
        patch(
            "ee.agenthub.text_eval_agent.eval_text_llm.get_file_from_s3",
            side_effect=ValueError("storage unavailable"),
        ),
        patch("model_hub.utils.kb_indexer.KBIndexer", return_value=indexer),
        pytest.raises(exceptions.UpstreamUnavailableError) as raised,
    ):
        EvalTextLLM(
            llm=Mock(),
            knowledge_base_id=str(org_kbs.kb_a.id),
            organization_id=str(org_kbs.org_a.id),
            workspace_id=str(org_kbs.ws_a.id),
        ).generate_cot_response("Evaluate", {"output": "answer"}, "Plan", [])

    assert raised.value.told == getattr(exceptions, told)


def test_eval_orchestrator_search_kb_reads_only_the_callers_org_kb(org_kbs):
    # The orchestrator only reads available_resources from the brief here.
    scout_brief = {"available_resources": {}}

    def make_orchestrator(kb_id):
        config = EvalConfig(
            criteria="Is the response polite?",
            input_scope="span",
            source_id="span-x",
            kb_id=kb_id,
            organization_id=str(org_kbs.org_a.id),
            workspace=org_kbs.ws_a,
        )
        return EvalOrchestrator(eval_config=config, scout_brief=scout_brief)

    # Media preloading reads the source span and plays no part in KB search.
    with patch.object(EvalOrchestrator, "_preload_media"):
        foreign = make_orchestrator(str(org_kbs.kb_b.id))
        own = make_orchestrator(str(org_kbs.kb_a.id))

    assert foreign._org_id == str(org_kbs.org_a.id)
    assert own._org_id == str(org_kbs.org_a.id)

    # A KB owned by another organization reads as not found, even when it is
    # the one connected on the config, and the index is never searched.
    with patch("model_hub.utils.kb_indexer.KBIndexer") as indexer:
        result = foreign._tool_search_kb(query="policy", kb_id=str(org_kbs.kb_b.id))

    assert result == {"error": "Knowledge base not found.", "chunks": []}
    indexer.return_value.search.assert_not_called()

    # The caller's own connected KB is searched by its id.
    with patch("model_hub.utils.kb_indexer.KBIndexer") as own_indexer:
        own_indexer.return_value.search.return_value = [{"chunk_text": "policy"}]
        own_result = own._tool_search_kb(query="policy", kb_id=str(org_kbs.kb_a.id))

    assert own_result["chunks"] == [{"chunk_text": "policy"}]
    own_indexer.return_value.search.assert_called_once_with(
        kb_id=str(org_kbs.kb_a.id), query="policy", top_k=5
    )
