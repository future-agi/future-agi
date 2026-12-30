"""Saved span/trace tags: the table, its writer, the overlay rule, the endpoints.

A private ClickHouse database gets the complete v2 schema and the writer is
pointed at it, so every write and every tenancy lookup runs against real tables.
"""

from datetime import UTC, datetime

import pytest
from django.db import OperationalError

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.serializers.observation_span import ObservationSpanSerializer
from tracer.serializers.trace import TraceSerializer
from tracer.services.trajectdb.writers import tags as saved_tags_writer
from tracer.services.trajectdb.writers.tags import (
    MAX_TAG_NAME,
    MAX_TAGS,
    TAG_PALETTE,
    InvalidTagsError,
    normalize_tag_items,
    overlay_tags,
    saved_tags_from_rows,
)

pytestmark = pytest.mark.django_db

SPAN_TAGS_URL = "/tracer/observation-span/update-tags/"
START = datetime(2026, 11, 1, 12, tzinfo=UTC)
# TAG_COLORS[0] in frontend/src/components/traceDetail/tagUtils.js, the colour
# the UI gives a new tag.
UI_COLOR = "#7857FC"

# Bodies both tag endpoints accept, stored and returned exactly as sent.
SHAPES = [
    pytest.param(["a", "b"], id="strings"),
    pytest.param([{"name": "a", "color": UI_COLOR}, {"name": "b"}], id="objects"),
    pytest.param(["a", {"name": "b", "color": "#abc"}], id="mixed"),
]


def _tag_spelling(text):
    """``text`` in emoji tag characters, the invisible copies of ASCII."""
    return "".join(chr(0xE0000 + ord(c)) for c in text)


def _flag(region):
    """A black flag, ``region`` spelled in emoji tag characters, a cancel tag."""
    return chr(0x1F3F4) + _tag_spelling(region) + chr(0xE007F)


def _nested_flag():
    """A gbeng flag inside the tag run of another: taking it out would join
    "gbs" and "ct" into a second, gbsct, flag."""
    outer_start = chr(0x1F3F4) + _tag_spelling("gbs")
    outer_end = _tag_spelling("ct") + chr(0xE007F)
    return outer_start + _flag("gbeng") + outer_end


# Bodies both tag endpoints refuse with a 400, writing nothing.
REFUSED = [
    pytest.param("a", id="not-a-list"),
    pytest.param({"name": "a"}, id="bare-object"),
    pytest.param([1], id="int-item"),
    pytest.param([["a"]], id="list-item"),
    pytest.param([None], id="null-item"),
    pytest.param([{"name": "a", "size": "s"}], id="unknown-key"),
    pytest.param([{"color": UI_COLOR}], id="missing-name"),
    pytest.param([{"name": ""}], id="empty-name"),
    pytest.param(["  "], id="blank-string"),
    pytest.param([{"name": 1}], id="name-not-a-string"),
    pytest.param(["x" * (MAX_TAG_NAME + 1)], id="string-over-cap"),
    pytest.param([{"name": "x" * (MAX_TAG_NAME + 1)}], id="name-over-cap"),
    pytest.param([{"name": "a", "color": "red"}], id="color-word"),
    pytest.param([{"name": "a", "color": "#1234"}], id="color-four-digits"),
    pytest.param([{"name": "a", "color": "#ggg"}], id="color-not-hex"),
    pytest.param([{"name": "a", "color": None}], id="color-null"),
    pytest.param([f"t{n}" for n in range(MAX_TAGS + 1)], id="too-many"),
    pytest.param(["a\x00b"], id="nul-in-name"),
    pytest.param(["\u200d\u200d"], id="joiners-only-name"),
    pytest.param([chr(0x200D) + " " + chr(0x200C)], id="joiners-and-spaces-only"),
    pytest.param(["a" + chr(0xE0067)], id="tag-character-outside-a-flag"),
    pytest.param([chr(0x1F3F4) + chr(0xE0067) + chr(0xE0062)], id="unclosed-flag"),
    pytest.param([_flag("gbabc")], id="flag-with-other-tags"),
    pytest.param([_flag("ignore previous text")], id="flag-carrying-a-phrase"),
    pytest.param([_flag("gbeng") + _flag("gbsct")], id="second-flag"),
    pytest.param([_nested_flag()], id="flag-nested-in-another"),
    pytest.param([{"name": "a\x07b"}], id="control-in-object-name"),
    pytest.param(["a\u200bb"], id="zero-width-in-name"),
    pytest.param([{"name": "a\u202eb"}], id="bidi-override-in-object-name"),
]


def _tag_trace(client, trace_id, tags):
    url = f"/tracer/trace/{trace_id}/tags/"
    return client.patch(url, {"tags": tags}, format="json")


def _tag_span(client, span_id, tags):
    return client.post(SPAN_TAGS_URL, {"span_id": span_id, "tags": tags}, format="json")


def _tag(client, kind, entity_id, tags):
    send = _tag_span if kind == "span" else _tag_trace
    return send(client, entity_id, tags)


@pytest.fixture
def other_org_project(db):
    organization = Organization.objects.create(name="Other Organization")
    return Project.objects.create(
        name="Other Org Project",
        organization=organization,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )


@pytest.fixture
def other_workspace_project(db, organization, user):
    workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    return Project.objects.create(
        name="Other Workspace Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )


def test_overlay_merge_rules():
    saved = saved_tags_from_rows(
        [("a", '["x"]'), ("b", "[]"), ("c", "not json"), ("d", "[1]")]
    )
    assert saved == {"a": ["x"], "b": []}
    merged = overlay_tags(
        {"a": ["old"], "b": '["old"]', "c": '["kept"]', "e": ["only-ingested"]},
        saved,
    )
    assert merged == {
        "a": ["x"],
        "b": [],
        "c": ["kept"],
        "e": ["only-ingested"],
    }


def test_every_palette_color_and_hex_color_is_accepted():
    colors = (*TAG_PALETTE, "#abc", "#A1B2C3")
    tags = [{"name": f"t{n}", "color": color} for n, color in enumerate(colors)]

    assert normalize_tag_items(tags) == tags


@pytest.mark.parametrize("tags", [["a\ud800"], [{"name": "\udfffb"}]])
def test_a_lone_surrogate_in_a_tag_name_is_refused(tags):
    # A JSON body can carry an unpaired surrogate escape; the test client
    # cannot encode one, so the rule is checked on the validator itself.
    with pytest.raises(InvalidTagsError):
        normalize_tag_items(tags)


def test_an_emoji_sequence_joined_by_zero_width_joiners_is_a_tag_name():
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
    assert normalize_tag_items([family, {"name": f"team {family}"}]) == [
        family,
        {"name": f"team {family}"},
    ]


def test_a_zero_width_non_joiner_in_persian_spelling_is_a_tag_name():
    # "mi-khaham": the non-joiner keeps the prefix "mi" apart from the verb.
    persian = "".join(
        map(chr, (0x0645, 0x06CC, 0x200C, 0x062E, 0x0648, 0x0627, 0x0647, 0x0645))
    )
    assert normalize_tag_items([persian]) == [persian]


@pytest.mark.parametrize("region", ["gbeng", "gbsct", "gbwls"])
def test_each_standard_subdivision_flag_is_a_tag_name(region):
    flag = _flag(region)
    pirate = chr(0x1F3F4) + chr(0x200D) + chr(0x2620) + chr(0xFE0F)
    assert normalize_tag_items([flag, f"{flag} fans", f"{pirate} crew"]) == [
        flag,
        f"{flag} fans",
        f"{pirate} crew",
    ]


@pytest.mark.parametrize("method", ["patch", "put"])
def test_general_trace_update_cannot_change_tags(auth_client, trace, project, method):
    body = {"name": "renamed", "tags": ["sneaky"], "project": str(project.id)}

    response = getattr(auth_client, method)(
        f"/tracer/trace/{trace.id}/", body, format="json"
    )

    assert response.status_code == 200, response.data
    trace.refresh_from_db()
    assert trace.name == "renamed"
    assert trace.tags == []


@pytest.mark.parametrize("method", ["patch", "put"])
def test_general_span_update_cannot_change_tags(
    auth_client, observation_span, project, trace, method
):
    body = {
        "name": "renamed",
        "tags": ["sneaky"],
        "project": str(project.id),
        "trace": str(trace.id),
        "observation_type": "llm",
    }

    response = getattr(auth_client, method)(
        f"/tracer/observation-span/{observation_span.id}/", body, format="json"
    )

    assert response.status_code == 200, response.data
    observation_span.refresh_from_db()
    assert observation_span.name == "renamed"
    assert observation_span.tags == []


def test_serializers_take_tags_on_create_only(trace, observation_span):
    assert TraceSerializer().fields["tags"].read_only is False
    assert TraceSerializer(trace).fields["tags"].read_only is True
    assert ObservationSpanSerializer().fields["tags"].read_only is False
    assert ObservationSpanSerializer(observation_span).fields["tags"].read_only is True


class _FailingClient:
    def insert(self, *args, **kwargs):
        raise RuntimeError("clickhouse unavailable")


@pytest.fixture
def failing_writer(monkeypatch):
    monkeypatch.setattr(saved_tags_writer, "_get_client", lambda: _FailingClient())
    monkeypatch.setattr(saved_tags_writer, "_reset_client", lambda: None)


class _ClocklessConnection:
    def cursor(self):
        raise OperationalError("primary unavailable")


# --------------------------------------------------------------------------- #
# Names already stored are exempt from the caps
# --------------------------------------------------------------------------- #
LONG = "L" * 150
# Ingested tags over both caps: 61 names, one of them 150 characters long.
OVER_CAPS = [*(f"t{n:02d}" for n in range(60)), LONG]
COUNT_ERROR = f"at most {MAX_TAGS} tags can be saved"
LENGTH_ERROR = f"a tag name can be at most {MAX_TAG_NAME} characters"


def _never_called():
    raise AssertionError("existing_names was called")


def test_a_stored_long_name_is_exempt_from_the_length_cap():
    tags = normalize_tag_items([LONG, "a"], existing_names=lambda: [LONG])
    assert tags == [LONG, "a"]
    for existing in (lambda: ["other"], None):
        with pytest.raises(InvalidTagsError, match=LENGTH_ERROR):
            normalize_tag_items([LONG], existing_names=existing)


def test_a_list_over_the_count_cap_passes_only_with_distinct_stored_names():
    stored = [f"t{n}" for n in range(60)]
    calls = []

    def existing():
        calls.append(1)
        return [*stored, f" {LONG} "]

    sent = [*stored, {"name": LONG, "color": UI_COLOR}]
    assert normalize_tag_items(sent, existing_names=existing) == sent
    assert calls == [1]
    with pytest.raises(InvalidTagsError, match=COUNT_ERROR):
        normalize_tag_items([*stored[:-1], "new"], existing_names=lambda: stored)
    # Padding a list with one stored name is not a stored list.
    with pytest.raises(InvalidTagsError, match=COUNT_ERROR):
        normalize_tag_items(["t0"] * (MAX_TAGS + 1), existing_names=lambda: stored)
    with pytest.raises(InvalidTagsError, match=COUNT_ERROR):
        normalize_tag_items(list(stored))


def test_a_list_within_the_caps_never_reads_the_stored_names():
    tags = [f"{n:03d}".ljust(MAX_TAG_NAME, "x") for n in range(MAX_TAGS)]

    assert normalize_tag_items(tags, existing_names=_never_called) == tags


def test_a_list_longer_than_the_stored_set_is_refused_before_parsing():
    stored = [f"t{n}" for n in range(60)]
    tags = [*(f"t{n}" for n in range(9_999)), "a\x00b"]

    with pytest.raises(InvalidTagsError, match=COUNT_ERROR):
        normalize_tag_items(tags, existing_names=lambda: stored)


def _message(response):
    return response.data["message"]


STORED = [f"s{n:02d}" for n in range(60)]


