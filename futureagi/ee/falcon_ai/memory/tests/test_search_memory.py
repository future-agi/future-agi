"""``search_memory``: what it finds, in which order, and what it says when it cannot."""

from __future__ import annotations

import json
import threading
import time
from contextlib import nullcontext
from unittest.mock import patch

import pytest
from django.db import OperationalError, connection, transaction

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from ai_tools.base import ToolContext
from ai_tools.registry import registry
from ee.agent_runtime.tool_effects import effect_of
from ee.falcon_ai.memory import SearchMemoryTool
from ee.falcon_ai.models import FalconMemory
from ee.falcon_ai.toolkit.results import RunResults
from tfc.middleware.workspace_context import workspace_context

database = pytest.mark.django_db(transaction=True)


def search(context, query, **params):
    return SearchMemoryTool().run({"query": query, **params}, context)


def found(context, query, **params) -> list[str]:
    result = search(context, query, **params)
    assert not result.is_error, result.content
    return [memory["key"] for memory in result.data["memories"]]


# ── What it finds ─────────────────────────────────────────────────────────────

MEMORIES = {
    "zh_deploy": "生产部署必须从发布分支开始，并且需要两个人批准。",
    "zh_mixed": "调用api_v2接口之前先登录。",
    "ja_deploy": "本番デプロイはリリースブランチから行う。",
    "th_deploy": "การปรับใช้ต้องทำจากสาขาหลัก",
    "ko_deploy": "프로덕션 배포는 릴리스 브랜치에서 합니다.",
    "ar_returns": "سياسة الاسترجاع موجودة في الملف الرئيسي.",
    "hi_rule": "निर्यात नीति: फ़ाइलें सात दिन रखें",
    "ru_calls": "Записи разговоров хранятся 90 дней, затем удаляются.",
    "de_returns": "Rückgaben werden nur beim Kunden abgeholt.",
    # The accent as a sign of its own, as a Mac writes it.
    "fr_shop": "Le cafe\u0301 ferme a\u0300 minuit.",
    "purge": "Exports are deleted after seven days.",
    "dataset_names": "Every table is called product-purpose-week.",
    "policy": "The refund policy is in the help centre.",
    "capital": "Rapid replies matter; reexporting is slow.",
}


@database
@pytest.mark.parametrize(
    "query, want",
    [
        # No spaces between the words, so a word stands inside a sentence.
        ("发布分支", ["zh_deploy"]),
        ("部署", ["zh_deploy"]),
        ("部署需要谁批准？", ["zh_deploy"]),
        ("リリース", ["ja_deploy"]),
        ("สาขา", ["th_deploy"]),
        ("api_v2", ["zh_mixed"]),
        # Something is glued to the word: a particle behind it, an article before it.
        ("배포", ["ko_deploy"]),
        ("배포를 어디서 하나요?", ["ko_deploy"]),
        ("ملف", ["ar_returns"]),
        # Other alphabets and other cases.
        ("नीति", ["hi_rule"]),
        ("ЗАПИСИ", ["ru_calls"]),
        ("RÜCKGABEN", ["de_returns"]),
        ("Ru\u0308ckgaben", ["de_returns"]),
        ("café", ["fr_shop"]),
        # One and many.
        ("export", ["purge"]),
        ("exports", ["purge"]),
        ("policies", ["policy"]),
        ("tables", ["dataset_names"]),
        # In the key alone, whose words an underscore parts.
        ("dataset", ["dataset_names"]),
        ("names", ["dataset_names"]),
        # A short word is a whole word: not "capital" and not "rapid".
        ("api", ["zh_mixed"]),
        ("cap", []),
        # Nothing of a pattern works as one, and nothing breaks.
        (".*", []),
        ("%", []),
        ("_", []),
        ("(((", []),
        ("[[:alpha:]]", []),
        ("\\", []),
        ("'; DROP x; --", []),
        ("seven|purge", ["purge"]),
        ("unicorns", []),
    ],
)
def test_words_are_found_in_every_language(context, remember, query, want):
    remember(MEMORIES.items())
    assert found(context, query) == want


@database
def test_an_ordinary_question_brings_the_memory_that_answers_it(context, remember):
    filler = (
        "The team for area {} is in the handbook and it is reviewed for the quarter."
    )
    remember(
        [
            *[(f"note_{number}", filler.format(number)) for number in range(60)],
            ("export_retention", "Export files are kept for 14 days and then purged."),
        ]
    )
    # "The", "is" and "for" are no reason to bring the other sixty.
    result = search(context, "how long is an export kept for the customer")
    assert [m["key"] for m in result.data["memories"]] == ["export_retention"]
    # It says how many matched, not how many it returned.
    result = search(context, "is the export or the handbook reviewed")
    assert (result.data["count"], result.data["total"]) == (20, 61)
    said = json.loads(result.content)
    assert (said["total"], len(said["results"])) == (61, 20)
    assert "20 of 61" in said["note"]


@database
def test_more_of_the_words_and_rarer_ones_come_first_then_newer_ones(context, remember):
    remember(
        [
            ("newest", "release train"),
            ("second", "release train"),
            ("rare", "release approval"),
            ("both", "release train approval"),
            *[(f"other_{number}", "release train") for number in range(5)],
        ]
    )
    assert found(context, "train approval", limit=4) == [
        "both",
        "rare",
        "newest",
        "second",
    ]
    assert found(context, "train approval", limit=1) == ["both"]


@database
def test_a_long_memory_comes_back_whole(context, remember):
    value = "start " + "x" * 3_988 + " end."
    remember([("runbook", value)])
    result = search(context, "runbook")
    assert len(value) == 3_999
    assert result.data["memories"][0]["value"] == value
    assert json.loads(result.content) == {
        "total": 1,
        "results": [{"key": "runbook", "value": value}],
    }


@database
def test_the_model_reads_whole_memories_and_can_read_on(context, remember):
    """The result goes through the store of a run, which shows 12,000 characters."""
    remember([(f"alpha_{n:02d}", f"alpha {n}\n" + "z" * 3_000) for n in range(40)])
    tool, results = SearchMemoryTool(), RunResults()
    result = tool.run({"query": "alpha", "limit": 40}, context)
    assert len(result.content) > 100_000
    stored = results.add(
        tool=tool,
        args={"query": "alpha", "limit": 40},
        content=result.content,
        data=result.data,
        is_error=False,
        max_chars=12_000,
    )
    assert len(stored.view) <= 12_000
    shown = [n for n in range(40) if f'"alpha_{n:02d}"' in stored.view]
    assert shown == [0, 1, 2]
    assert stored.view.count("z" * 3_000) == 3
    assert "40" in stored.view and stored.handle in stored.view
    rest = results.read_tool.run({"handle": stored.handle, "offset": 39}, context)
    assert '"alpha_39"' in rest.content and "z" * 3_000 in rest.content


# ── How long it takes ─────────────────────────────────────────────────────────


@database
def test_the_longest_question_over_a_thousand_memories(context, remember):
    remember([(f"k{n}", f"value {n} " + "lorem ipsum " * 330) for n in range(1_000)])
    longest = " ".join(f"zq{number}" for number in range(1_000))[:4_000]
    begin = time.monotonic()
    result = search(context, longest)
    seconds = time.monotonic() - begin
    assert not result.is_error and result.data["total"] == 0
    # Postgres would end it after 5 s. It took 40 s before the words were limited.
    assert seconds < 5.0


@database
def test_postgres_ends_a_search_that_takes_too_long(context, remember):
    remember(MEMORIES.items())
    held, release = threading.Event(), threading.Event()

    def hold():
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                table = FalconMemory._meta.db_table
                cursor.execute(f'LOCK TABLE "{table}" IN ACCESS EXCLUSIVE MODE')
                held.set()
                release.wait(30)
        finally:
            connection.close()

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert held.wait(10)
        begin = time.monotonic()
        with patch("ee.falcon_ai.memory.search_tool._SEARCH_SECONDS", 0.3):
            result = search(context, "exports")
        assert time.monotonic() - begin < 5.0
    finally:
        release.set()
        thread.join()
    assert result.is_error and "not available right now" in result.content


# ── What it says when it cannot, and to whom it answers ───────────────────────


@database
def test_a_fault_is_never_reported_as_nothing_saved(context, remember):
    remember(MEMORIES.items())
    with patch(
        "ee.falcon_ai.memory.search_tool.search_memories",
        side_effect=OperationalError("connection to 10.0.0.7 lost"),
    ):
        result = search(context, "exports")
    assert result.is_error and "not available right now" in result.content
    assert "No matching" not in result.content and "10.0.0.7" not in result.content
    # And when nothing matches, that is no error.
    nothing = search(context, "unicorns")
    assert not nothing.is_error and nothing.content.startswith("No matching")
    assert nothing.data == {"count": 0, "total": 0, "memories": []}


@database
@pytest.mark.parametrize("ambient", ["none", "the other workspace"])
def test_only_the_callers_workspace_is_searched(context, remember, ambient):
    other = Workspace.no_workspace_objects.create(
        name="Other workspace",
        organization=context.organization,
        created_by=context.user,
        is_active=True,
        is_default=False,
    )
    remember([("own", "exports go to the north")])
    remember([("neighbour", "exports go to the south")], workspace=other)
    around = nullcontext()
    if ambient != "none":
        around = workspace_context(other, context.organization, context.user)
    tool = SearchMemoryTool()
    # Not through run(), which sets the ambient workspace itself.
    with around:
        result = tool.execute(tool.input_model(query="exports"), context)
    assert result.data["memories"] == [
        {
            "id": result.data["memories"][0]["id"],
            "key": "own",
            "value": "exports go to the north",
        }
    ]
    assert result.data["total"] == 1


@database
def test_a_row_of_another_organization_in_this_workspace_is_not_found(
    context, remember
):
    remember([("own", "refunds take a week")])
    FalconMemory.no_workspace_objects.create(
        organization=Organization.objects.create(name="Other organization"),
        workspace=context.workspace,
        key="foreign",
        value="refunds of others",
    )
    result = search(context, "refunds of others")
    assert [memory["key"] for memory in result.data["memories"]] == ["own"]
    assert result.data["total"] == 1 and "foreign" not in result.content


@database
def test_a_word_of_every_memory_is_still_found(context, remember):
    """Whoever searches for it wants them. Only a chat turn does not."""
    remember([(f"note_{number}", f"refund {number}") for number in range(40)])
    assert search(context, "refund").data["total"] == 40


@database
def test_a_deleted_memory_is_not_found(context, remember):
    ids = remember([("gone", "refunds are free"), ("kept", "refunds take a week")])
    assert found(context, "refunds") == ["gone", "kept"]
    FalconMemory.no_workspace_objects.get(pk=ids[0]).delete()
    result = search(context, "refunds")
    assert [memory["key"] for memory in result.data["memories"]] == ["kept"]
    assert result.data["total"] == 1 and "free" not in result.content


@database
def test_a_caller_without_access_is_told_so(context, remember, django_user_model):
    remember(MEMORIES.items())
    stranger = django_user_model.objects.create_user(
        email="memory-stranger@example.invalid",
        password="Synthetic-memory-password-3",
        name="Stranger",
    )
    tool = SearchMemoryTool()
    for caller in (
        ToolContext(stranger, context.organization, workspace=context.workspace),
        ToolContext(context.user, context.organization, workspace=None),
    ):
        result = tool.execute(tool.input_model(query="exports"), caller)
        assert (result.is_error, result.error_code) == (True, "PERMISSION_DENIED")
        assert "seven days" not in result.content


def test_it_only_reads_and_only_a_v2_run_has_it():
    tool = SearchMemoryTool()
    assert tool.annotations == {"readOnlyHint": True}
    assert effect_of(tool) == "read"
    assert registry.get("search_memory") is None
    assert "search_memory" not in {tool.name for tool in registry.list_all()}
