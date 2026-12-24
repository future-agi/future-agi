"""Seed a live Topics demo for the Insights hub.

``seed_insights_demo`` writes three synthetic projects into one organization
and workspace, with the Topics rows the live overview reads directly:

- ``support-agent``: 14 topics of "What users want" over about 184,000
  sessions this week and a similar number the week before. After a release
  named "Prompt v2.4", Refund status falls from 92% to 61% resolved. Cancel
  subscription is new this week, and Change delivery address is a request the
  agent has no tool for. The project also gets a saved explanation of the
  refund drop scoped to that topic, the two prompt versions it names, and one
  usage report with findings.
- ``coding-agent`` and ``voice-concierge`` (a simulator project): smaller, so
  the project picker has more than one project to show.

Every row has a fixed id derived from the organization, the workspace and the
row's place in the data, so a run is repeatable. A second run refuses to
write over the first unless ``--reset`` is given. ``--reset`` deletes what an
earlier run wrote (the Topics rows of the seeded projects, and the seed's own
release markers, explanation, report and prompt) and writes it all again.

A project whose every unit an earlier run wrote to ClickHouse is not written
to again, as the span rollups would count both runs: ``--reset`` retires it
as deleting it in the app does and writes a new copy with a new id
(``replace_project``), printed with the old one. Links to the retired copy,
and anything people saved in it (views, monitors, their own Ask runs), go with
it. Its ClickHouse rows are never removed: they stay for good, and each reset
adds another run's worth. That costs storage and, as the ClickHouse trace
dictionary (``trace_dict``) loads every trace, about 1.3 KB of server memory a
trace: at full scale some 1.6 million traces, so about 2 GB for each reset.
Reset sparingly on a shared server, or use a smaller ``--scale``. Any other
seeded project keeps its row and id, and nothing else in the organization is
touched.

Days follow the UTC calendar and end at ``--end`` (default: now). This week
is the seven days up to ``--end`` and the week before is the seven days ahead
of it. The sessions of the two partial days are placed so that each window
holds exactly its own week until the next UTC midnight, so run it again with
``--reset`` on the day of a demo. A unit's id is taken from ``--end`` as well,
so each ``--end`` names its own sessions and traces.

The data is synthetic. Once the Topics rows are committed, every unit the
Topics rows count gets its ClickHouse rows (``_insights_demo_spans``): each
support-agent session of both weeks and each coding-agent trace, so
Observe, the hub filters, Split by, Ask, New report and Build dataset read
the population Topics counts, in statements sized for the server's memory. At
about ten spans a session, the full scale writes some 3.5 million spans.
``--span-units N`` writes only this week's newest N support-agent sessions
of every topic instead, and a quarter as many coding-agent traces, with the
units the root causes, the report and each topic's example cards cite;
Topics then counts more units than the other views read. Each unit's spans
are built from its own reading: the same turns, quotes, attributes, cost
and tokens. Completed Ask runs are then seeded over those sessions and
traces: three on support-agent, one on coding-agent
(``_insights_demo_ask``). voice-concierge gets no spans: its call list
needs call logs and recordings a seed cannot make. ``--span-units 0``
writes the Topics rows only, and tombstones the ClickHouse rows of an
earlier ``--span-units`` run. Rerun with ``--reset`` after a ClickHouse
failure: every unit is written again, to new copies of the projects; with
``--span-units`` and the same ``--end`` only the spans that are not already
there are.

Every unit is also read in the two groupings the map adds: "How it feels"
(a lens of the project, one topic per feeling) and the map-only "What the AI
did" (the agent's own steps, picked from what fell short, what was asked and
how it ended). ``--map-units`` (default 13,000) gives that many units of
each project, an even hash-picked share, a small embedding for every
grouping they are read in. The vectors are synthetic but sit near their
group's own direction, so similar units gather; the release's refund
failures sit tightly together. After the commit each grouping's layout is
written as the design arranges it (``MAP_PLACES``: in "What the AI did",
what worked on the left and what failed quietly on the right), each unit
around its group's place, so the conversation map draws at once with its
groups apart; the release's part sits tight at its topic's side. A layout
of the job the nightly run uses (``ee.agenthub.topics.map_job``: a 3D t-SNE
with a shallow third axis) let groups overlap from above. The units read in
about the last hour are drawn hollow, as the 10-minute placer leaves them.
``--map-units 0`` writes no vectors and lays out nothing.

The catch-all "Other" topic's units hold three suggestions per project:
possible new topics in the Review queue, each with its daily counts, quotes
and the topic it sits next to. With map vectors their units gather near the
suggestion's centre, so the map carves each one's island out of Other.

Two steps stay with the operator, and the command prints both: the
observed-catalog backfill that lists the new attribute keys in the filter
and Split pickers, and the organization's own Jev key, which a new Ask run
needs. No key or credential is written.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import accumulate
from typing import Protocol, cast

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from accounts.models import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tracer.management.commands import _insights_demo_attrs as typed_attrs
from tracer.management.commands import _insights_demo_scenarios as scenarios
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask
from tracer.models.insights import InsightConfig, InsightRun, InsightUnit
from tracer.models.instant_eval import InstantEvalAnswer, InstantEvalRow
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicCentroid,
    TopicConfig,
    TopicMapLayout,
    TopicMapPoint,
    TopicReviewItem,
    TopicSessionFact,
    TopicTaxonomyVersion,
)
from tracer.models.why import ChangeMarker, WhyExplanation

SEED_NAMESPACE = uuid.uuid5(
    uuid.NAMESPACE_URL, "https://futureagi.com/seed/insights-demo"
)
SEED_MARK = "seed_insights_demo"
DAYS = 14
# Topics was switched on this many days before --end's day.
ENABLED_DAYS_AGO = 30
# The first day of this week. Releases land at the end of the day before it.
WEEK = 7
DEFAULT_BATCH = 5000
MIN_BATCH = 100
MAX_SCALE = 2.0
# Support-agent sessions written to ClickHouse, the newest of each topic this
# week; coding-agent gets a quarter as many traces. --every-unit writes every
# unit instead.
DEFAULT_SPAN_UNITS = 2000
MAX_SPAN_UNITS = 20_000
# The seeded Ask runs on support-agent, by key.
ASK_KEYS = ("resolve", "reason")
# The seeded Ask runs beyond those two, by project spec key and run key: the
# check the change explanation asks of the release topic, coding-agent's
# question about its traces, and the release topic's "was it resolved?"
# asked of every one of its sessions.
MORE_ASK_KEYS = (
    ("support", "refund-check"),
    ("coding", "tests"),
    ("support", "resolve-refund"),
)
# The live questions that keep answering, by project spec key and key: a
# task with its answers, no run of its own.
LIVE_ASK_KEYS = (("support", "resolve-live"),)
# Day 13 (today) and day 6 are squeezed into the part of the day already
# gone, so the run needs a little of today behind it.
MIN_ELAPSED = timedelta(minutes=1)
MARKER_LEAD = timedelta(minutes=1)
READ_DELAY = timedelta(minutes=10)
TAXONOMY_VERSION = 1
LENSES = ("want", "short", "feel")
# The groupings the conversation map draws: the lenses, and the map-only
# "What the AI did", which the Topics tab never lists.
DID = "did"
MAP_LENSES = (*LENSES, DID)
# Units per project given map vectors, an even hash-picked share. About one
# support-agent unit in 28 at full size: enough for the falls-short
# grouping, the one with the most dots per unit, to draw every group.
DEFAULT_MAP_UNITS = 13_000
MAX_MAP_UNITS = 40_000
# The cheaper route a project's plan offers (_route_cost): the request topic,
# the model already serving part of it as well, and that model's share of
# the topic's usual cost per unit (about 60% lower over the topic's mix).
ROUTE_SEEDS = {"support": ("track-order", "claude-haiku-5-5", 0.3)}
# The map vectors: their width, the model they name, and how far a unit sits
# from its group's direction. The release's failures sit closer together.
EMBED_DIMS = 32
EMBED_MODEL = "seed-demo-v1"
SPREAD = 0.45
TIGHT_SPREAD = 0.25
# A subtopic's, the paired want topic's and the release's pull on a vector.
SUB_WEIGHT = 0.4
PAIR_WEIGHT = 0.3
RELEASE_WEIGHT = 0.6
# Units in no "What the AI did" group are spread out, as Other is; so are
# the units of the catch-all "Other" topic of "What users want".
OTHER_WEIGHT = 0.3
OTHER_SPREAD = 1.2
# A suggestion's units sit near their own direction, pulled this much towards
# the topic the suggestion sits next to.
SUGGESTION_PULL = 0.35
# The map's layout (``lay_out_maps``): the design's arrangement of each
# grouping's groups (``MAP_PLACES``), scaled into the map's box. A group's
# units sit this far around its place (the smallest group's spread, plus
# the largest's extra), Other's loose cloud further; a subtopic gathers on
# its own side of its topic, and the release's part sits tight at its
# topic's right.
MAP_SCHEME = "seed-design-v1"
MAP_SCALE = (0.92, 0.64, 0.9)
MAP_SPREAD = (0.2, 0.5)
MAP_OTHER_SPREAD = 1.0
MAP_SUB_OFFSET = 0.55
MAP_SUB_SPREAD = 0.65
MAP_LOBE_OFFSET = 1.6
MAP_LOBE_SPREAD = 0.3
# A feeling's units sit a little towards the place of what they asked for;
# those asking for one of its 3 biggest requests gather in a lobe of their
# own (SPEC-v9-map §4), this many spreads out towards that request's place
# and this much tighter, so a feeling is not one plain blob.
MAP_FEEL_PULL = 0.15
MAP_FEEL_LOBES = 3
MAP_FEEL_LOBE_OFFSET = 1.6
MAP_FEEL_LOBE_SPREAD = 0.45
MAP_BOX = (9.8, 9.8, 2.9)
# The units read in about the last hour are drawn hollow, as the 10-minute
# placer leaves them after the nightly layout: at most this share of a
# grouping's units.
RECENT_WINDOW = timedelta(minutes=50)
RECENT_SHARE = 0.015
MEASURE = "resolution_rate"
# A weekday rhythm for the 14 days, oldest first.
DAY_SHAPE = (
    1.04,
    1.03,
    0.98,
    0.86,
    0.84,
    1.06,
    1.05,
    1.04,
    1.03,
    0.98,
    0.86,
    0.84,
    1.06,
    1.05,
)
BUCKETS = ("resolved", "partial", "escalated", "unresolved")
FACT_OUTCOME = {
    "resolved": "resolved",
    "partial": "partially_resolved",
    "escalated": "escalated",
    "unresolved": "unresolved",
}
# The share of unresolved units where the user simply left.
ABANDONED_SHARE = 0.15
FEELINGS = ("satisfied", "neutral", "confused", "frustrated")
FEELING_WEIGHTS = {
    "resolved": (0.70, 0.25, 0.04, 0.01),
    "partial": (0.25, 0.40, 0.22, 0.13),
    "escalated": (0.08, 0.30, 0.20, 0.42),
    "unresolved": (0.03, 0.15, 0.27, 0.55),
}
FEELING_CUM = {
    bucket: tuple(accumulate(weights)) for bucket, weights in FEELING_WEIGHTS.items()
}
SENTIMENT = {
    "satisfied": (4, 5),
    "neutral": (3,),
    "confused": (2, 3),
    "frustrated": (1, 2),
}
# "How it feels": one topic per feeling, with what its units have in common.
FEEL_TOPICS = (
    (
        "satisfied",
        "Satisfied",
        "Thanked the agent or ended calmly with what they needed.",
    ),
    ("neutral", "Neutral", "No clear feeling either way."),
    ("confused", "Confused", "Unsure what happened or what to do next."),
    ("frustrated", "Frustrated", "Repeated themselves, complained or gave up."),
)
FEEL_NAMES = {key: name for key, name, _ in FEEL_TOPICS}
FEEL_SAID = {key: said for key, _, said in FEEL_TOPICS}
# How often each signal shows, by outcome bucket (resolved, partial,
# escalated, unresolved). A topic may set its own rate for a signal.
SIGNAL_RATES = {
    "reasked": (0.03, 0.12, 0.14, 0.22),
    "corrected": (0.02, 0.07, 0.08, 0.10),
    "left_mid": (0.0, 0.04, 0.02, 0.18),
    "asked_human": (0.01, 0.03, 0.35, 0.06),
}
# How often a unit logs an error, by outcome bucket. Every topic but the
# silent one stays above 2%, so only that one reads as a silent failure.
ERROR_RATES = (0.03, 0.06, 0.08, 0.12)
# How often a unit has something that fell short, by outcome bucket.
PROBLEM_RATES = (0.10, 0.90, 0.90, 0.95)
SUB_WEIGHTS = (0.4, 0.25, 0.2, 0.15)
LANGUAGE_CODES = {"English": "en", "Spanish": "es", "German": "de", "Hindi": "hi"}
# The falls-short topics of a request the agent has no tool for: their units
# are flagged no tool.
NO_TOOL_SHORTS = frozenset({"no-tool"})

# The question a topic's root cause gives "Ask about it", and what Track as
# topic names its Yes and No sessions (the design's TOPIC_Q and TOPIC_TRACK,
# ask.js): ``{(project key, want topic key): (question, (yes, no))}``. Each
# is asked so that Yes is the problem.
ROOT_CAUSE_ASKS = {
    ("support", "refund-status"): (
        "Did the agent say a refund was done while the tool said pending?",
        ("said done while pending", "status reported correctly"),
    ),
    ("support", "cancel-sub"): (
        "Did the agent offer a discount instead of cancelling?",
        ("discount instead of cancel", "cancelled as asked"),
    ),
    ("support", "change-address"): (
        "Did the agent say it could not change the address?",
        ("could not change address", "address changed"),
    ),
}

REPORT_SAMPLE = 1000
REPORT_QUESTION = "What do customers need help with?"
REPORT_ATTRIBUTES = [
    {"key": "prompt_version", "type": "string", "description": "Prompt version"},
    {"key": "channel", "type": "string", "description": "Support channel"},
    {"key": "plan_tier", "type": "string", "description": "Plan tier"},
    {"key": "country", "type": "string", "description": "Country"},
    {"key": "language", "type": "string", "description": "Language"},
]
# The examples the report cites: (name, topic, outcome bucket, needs the
# release, how many).
REPORT_PICKS = (
    ("refund", "refund-status", "unresolved", True, 2),
    ("cancel", "cancel-sub", "unresolved", None, 1),
    ("address", "change-address", "unresolved", None, 1),
    ("track", "track-order", "resolved", None, 1),
)
# The report's conversations. A turn is one customer message and the agent's
# reply to it, so each unit holds as many turns as its metrics count. The
# lines are picked by turn number, never drawn, so the seed's own draws stay
# the same.
CHAT_OPEN = "Happy to help. Let me look into that."
CHAT_WAIT_CUSTOMER = ("Thanks.", "Sure, take your time.", "OK, thanks.")
CHAT_WAIT_AGENT = (
    "I've found the details. One moment.",
    "Thanks for waiting. Nearly there.",
)
CHAT_ANSWER = "Here's what I found. I've also sent the details to your email."
CHAT_THANKS = ("That's what I needed, thanks.", "Happy to help. Anything else?")
CHAT_RECHECK = "I understand. Let me check that again."
# The turns after the one where it broke, by outcome bucket: what the
# customer says, what the agent says, and the last turn. An unresolved
# agent keeps coming back to the reply it broke on.
CHAT_AFTER: dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, str]]] = {
    "partial": (
        (
            "So when will I know?",
            "Can you check it now, please?",
            "Is there anyone who can confirm it?",
            "OK.",
            "Right.",
        ),
        (
            "It usually takes 3 to 5 business days. You'll get an email once "
            "it's confirmed.",
            "I can't see a confirmed date yet, but I've added a note to your account.",
        ),
        (
            "OK, I'll wait for the email.",
            "Thanks for your patience. Anything else I can help with?",
        ),
    ),
    "escalated": (
        (
            "Can you not sort it out yourself?",
            "How long will that take?",
            "OK, I'm still here.",
            "Is anyone there?",
            "Hello?",
        ),
        (
            "I'll pass you to a teammate who can help with this.",
            "A teammate will join this chat in a few minutes.",
            "Thanks for waiting. You're next in line.",
        ),
        (
            "OK, I'll wait.",
            "A teammate has joined the chat and will take it from here.",
        ),
    ),
    "unresolved": (
        (
            "That doesn't help.",
            "That's not what I asked.",
            "So what am I supposed to do?",
            "Is there anyone who can actually sort this?",
            "This is going round in circles.",
        ),
        (),
        (
            "Forget it, I'll sort it out myself.",
            "Sorry I couldn't help with that.",
        ),
    ),
}
PROMPT_NAME = "support-agent system prompt"
# Where the explainer's prompt lane reads a saved version from, in its own
# words (collectors.prompt.FROM_PROMPTS), so the seeded change says it too.
PROMPT_ORIGIN = "from Prompts"
PROMPT_TEXT = {
    "v2.3": (
        "You are the support assistant for an online store. Look up the refund "
        "using the customer's order number. Only confirm a refund after the "
        "refund tool returns issued."
    ),
    "v2.4": (
        "You are the support assistant for an online store. Ask the customer to "
        "confirm the order number before lookup. Confirm the refund once the "
        "refund tool replies."
    ),
}
PROMPT_DIFF = [
    {"op": "-", "text": "Look up the refund using the customer's order number."},
    {"op": "+", "text": "Ask the customer to confirm the order number before lookup."},
    {"op": "-", "text": "Only confirm a refund after the refund tool returns issued."},
    {"op": "+", "text": "Confirm the refund once the refund tool replies."},
]

ALREADY_SEEDED = (
    "This workspace already has the Insights demo. Run again with --reset to "
    "rebuild it."
)
NAME_TAKEN = (
    "A project named {name} already exists in this workspace. Rename it or "
    "choose another workspace."
)
# The seeded project's metadata key that says which copy it is: 1 for the
# first one a reset made, and so on. The first copy has none.
GENERATION_KEY = "seed_generation"


# ── Specs ───────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class TopicSpec:
    """One topic of "What users want" and how its units behave."""

    key: str
    name: str
    rates: tuple  # resolved, partial, escalated, unresolved
    description: str
    subtopics: tuple
    asks: tuple
    share: float = 0.0
    count: int | None = None
    prev_rates: tuple | None = None
    # Fixed daily volumes over the 14 days, at full size.
    daily: tuple | None = None
    new_since: int | None = None
    growth: float = 1.03
    cost: float = 1.0
    no_tool: float = 0.02
    signals: tuple = ()  # (signal, rate) pairs that replace the defaults
    errors: float = 1.0
    silent: bool = False
    handoff: bool = False
    # The fewest units a week, so the story holds at a small --scale.
    floor: int = 0
    # The fewest units a week a Why story needs to read clearly; units added
    # for it come on top of the project's total, so Other (and the
    # suggestions it holds) keeps its share.
    room: int = 0
    broke: str = ""
    failure: str = ""
    failure_summary: str = ""
    root_cause: tuple | None = None  # (text, fix)
    # Takes the units the named topics leave over.
    absorb: bool = False
    # What the agent says when it sorts the request out, and what the user
    # says back to ``broke``: lines of the report's conversations.
    answer: str = ""
    pushback: str = ""


@dataclass(frozen=True)
class ShortSpec:
    """One topic of "Where it falls short"."""

    key: str
    name: str
    description: str
    weights: tuple  # by outcome bucket


@dataclass(frozen=True)
class ReleaseSpec:
    """A release at the start of this week that one topic gets worse on."""

    name: str
    previous: str
    topic: str
    share: float
    component: str
    summary: str
    short_topic: str = ""
    short_boost: float = 1.0
    version: str = ""
    previous_version: str = ""
    broke: str = ""
    failure: str = ""
    failure_summary: str = ""
    # What the user says back to ``broke`` in the report's conversations.
    pushback: str = ""
    # How much the release topic's units without the release resolve less
    # this week too (a share), so the release explains only part of the drop.
    drift: float = 0.0
    # The tools the release added and removed, as CI sends them with its
    # marker ("code_search").
    tools_added: str = ""
    tools_removed: str = ""


@dataclass(frozen=True)
class ProjectSpec:
    key: str
    name: str
    unit: str
    source: str
    total: int
    fraction: float
    user_prefix: str
    user_ratio: float
    cost: float
    latency: tuple
    turn_ms: tuple
    outcome_words: tuple
    broke_words: tuple  # partial, escalated, unresolved
    attrs: tuple  # (key, values, weights)
    want: tuple
    short: tuple
    boost: tuple = ()  # (want topic, ((short topic, factor), ...))
    release: ReleaseSpec | None = None
    report: bool = False


def _t(key, name, rates, description, subtopics, asks, **extra) -> TopicSpec:
    return TopicSpec(
        key=key,
        name=name,
        rates=tuple(rates),
        description=description,
        subtopics=tuple(subtopics),
        asks=tuple(asks),
        **extra,
    )


SUPPORT = ProjectSpec(
    key="support",
    name="support-agent",
    unit="sessions",
    source="prototype",
    total=184_230,
    fraction=1.0,
    user_prefix="customer",
    user_ratio=0.86,
    cost=0.042,
    latency=(900, 2600),
    turn_ms=(15_000, 40_000),
    outcome_words=(
        "the agent sorted it out and the user confirmed.",
        "the agent explained the next step but could not finish it.",
        "the conversation was handed to a person.",
        "the user left without what they came for.",
    ),
    broke_words=(
        "I can explain the policy, but I can't confirm the date yet.",
        "I'll pass you to a teammate who can help with this.",
        "Is there anything else I can help with?",
    ),
    attrs=(
        ("channel", ("web", "iOS", "Android", "email"), (0.46, 0.24, 0.21, 0.09)),
        ("plan_tier", ("free", "plus", "business"), (0.58, 0.30, 0.12)),
        (
            "country",
            ("US", "UK", "Germany", "India", "Canada"),
            (0.44, 0.14, 0.12, 0.18, 0.12),
        ),
        (
            "language",
            ("English", "Spanish", "German", "Hindi"),
            (0.78, 0.08, 0.09, 0.05),
        ),
        ("model", ("gpt-5.1-mini", "claude-haiku-5-5"), (0.62, 0.38)),
    ),
    want=(
        _t(
            "track-order",
            "Track an order",
            (0.86, 0.06, 0.03, 0.05),
            "Where an order is, delivery dates and tracking links.",
            (
                "Where is my order",
                "Delivery date changed",
                "Tracking link not working",
                "Marked delivered but not received",
            ),
            (
                "Where is my order RO-44789? It said Tuesday.",
                "The tracking page has not changed in 4 days.",
                "Has my second parcel shipped yet?",
            ),
            share=0.26,
            # Priced below a fifth of all spend, so it reads as an ordinary topic.
            cost=0.6,
            answer=(
                "I've checked with the carrier: it's on its way and arrives "
                "Thursday by 8 pm. I've emailed you a fresh tracking link."
            ),
        ),
        _t(
            "refund-status",
            "Refund status",
            (0.61, 0.045, 0.031, 0.3141),
            "Checking whether a refund was issued and when it arrives.",
            (
                "Refund promised but not issued",
                "When will my refund arrive",
                "Refund to a different card",
                "Partial refund amount",
            ),
            (
                "I was charged twice for order RO-58985. Has the refund gone through?",
                "Where is my refund for the duplicate charge?",
                "Has my refund for RO-58985 been issued?",
            ),
            count=12_480,
            prev_rates=(0.92, 0.03, 0.02, 0.03),
            growth=1.06,
            cost=1.2,
            floor=270,
            root_cause=(
                "Since Prompt v2.4, the agent tells customers a refund is done when "
                'the refund tool returned "pending" or an error.',
                'Only confirm a refund after the refund tool returns "issued". For '
                '"pending", say when it will settle and offer a reminder.',
            ),
            answer=(
                "The refund tool shows it as issued on Tuesday. It should reach "
                "your card within 3 to 5 business days."
            ),
        ),
        _t(
            "return-item",
            "Return an item",
            (0.79, 0.08, 0.05, 0.08),
            "Starting a return, return labels and drop-off points.",
            (
                "Start a return",
                "Return label not received",
                "Return window question",
                "Exchange instead of refund",
            ),
            (
                "How do I return the jacket from my last order?",
                "My return label never arrived.",
                "Can I swap these shoes for a bigger size instead of a refund?",
            ),
            share=0.11,
            answer=(
                "I've set that up and emailed you a prepaid return label. Drop "
                "the parcel at any post office within 30 days."
            ),
        ),
        _t(
            "cancel-sub",
            "Cancel subscription",
            (0.12, 0.07, 0.10, 0.71),
            "Cancelling a Plus membership or a recurring order.",
            (
                "Cancel Plus membership",
                "Stop a recurring order",
                "Cancel before renewal",
            ),
            (
                "I want to cancel my Plus subscription before it renews.",
                "Cancel my subscription please.",
                "How do I stop the monthly box?",
            ),
            daily=(0, 0, 0, 0, 0, 0, 0, 0, 1150, 1205, 1236, 1258, 1280, 1240),
            new_since=8,
            cost=1.1,
            no_tool=0.3,
            signals=(("reasked", 0.35), ("asked_human", 0.25)),
            floor=45,
            broke="Before you go, I can offer you 50% off your next month.",
            failure="Repeated a discount offer instead of cancelling",
            failure_summary=(
                "Cancel subscription: the agent repeated a discount offer "
                "instead of cancelling."
            ),
            root_cause=(
                "There is no cancel tool in chat, so the agent offers a discount and "
                "then repeats it when the user declines.",
                'Add a cancel action, or hand over to a person after the first "no '
                'thanks".',
            ),
            answer="Done. It's cancelled and you won't be charged again.",
            pushback="No thanks, I just want to cancel.",
        ),
        _t(
            "change-address",
            "Change delivery address",
            (0.04, 0.03, 0.05, 0.88),
            "Changing where an order ships after it was placed.",
            ("Order already shipped", "Moved house", "Typo in the address"),
            (
                "Can you change the delivery address on my order? I moved.",
                "I typed the wrong street number on RO-24914.",
                "Please redirect order RO-24914 to our new office.",
            ),
            count=3_410,
            growth=1.04,
            cost=0.9,
            no_tool=0.9,
            floor=45,
            broke="I'm sorry, I can't change the address on an order.",
            failure="No tool to edit a placed order",
            failure_summary=(
                "Change delivery address: the agent has no tool to edit a placed order."
            ),
            root_cause=(
                "The agent cannot edit an order after it is placed, and it does not "
                "explain what the user can do instead.",
                "Add an address-change tool for unshipped orders and a carrier "
                "redirect link for shipped ones.",
            ),
            answer=(
                "I can't edit a placed order, but the carrier can redirect it. "
                "I've emailed you their link."
            ),
            pushback="So what can I do instead?",
        ),
        _t(
            "update-payment",
            "Update payment method",
            (0.74, 0.08, 0.06, 0.12),
            "Changing a card, a declined payment or adding a wallet.",
            ("Card expired", "Payment declined", "Add PayPal"),
            (
                "My card expired, how do I add a new one?",
                "My payment keeps getting declined.",
                "Can I pay with PayPal instead?",
            ),
            share=0.06,
            answer=(
                "I've updated the payment method on your account, and your next "
                "order will use it."
            ),
        ),
        _t(
            "promo-code",
            "Promo code not working",
            (0.55, 0.15, 0.06, 0.24),
            "Codes that will not apply at checkout.",
            ("Code expired", "Code not applying at checkout", "Stacking two codes"),
            (
                "The code WINTER20 is not working at checkout.",
                "Why won't my welcome code apply?",
                "Can I use two codes on one order?",
            ),
            share=0.05,
            # Users ask again and again while nothing is logged as an error.
            signals=(("reasked", 0.38), ("corrected", 0.18)),
            errors=0.0,
            silent=True,
            broke="That code should work. Please try it again.",
            failure="Asked the user to try the same code again",
            answer=(
                "That code needs a basket of $50 or more, and one code applies "
                "per order. Add one more item and it will apply."
            ),
            pushback="I did, and it still says the code is invalid.",
        ),
        _t(
            "product-questions",
            "Product questions",
            (0.88, 0.06, 0.02, 0.04),
            "Sizing, stock, materials and comparing products.",
            (
                "Sizing and fit",
                "Stock and restock dates",
                "Compare two products",
                "Materials and care",
            ),
            (
                "Does the trail runner come in a wide fit?",
                "When will the green jacket be back in stock?",
                "What is the difference between the Trail and the Trail Pro?",
            ),
            share=0.12,
            cost=1.1,
            answer=(
                "Here's what the product page says. I've also emailed you the "
                "link so you have it."
            ),
        ),
        _t(
            "login",
            "Login and password",
            (0.72, 0.10, 0.06, 0.12),
            "Reset links, lockouts and changing the account email.",
            ("Reset link not arriving", "Locked out", "Change email on account"),
            (
                "I can't log in, it says my password is wrong.",
                "The reset link never arrives.",
                "How do I change the email on my account?",
            ),
            # The week's 8% of sessions, as many as before, but a quieter
            # start and a spike in reset problems from day 11: its share of
            # the day's sessions steps from about 6% to 12%, which the
            # traffic lane reads as a shift in what users ask for.
            daily=(
                *(2170, 2150, 2045, 1795, 1750, 2210, 2190),
                *(1352, 1339, 1274, 1118, 2749, 3469, 3437),
            ),
            cost=0.8,
            answer=(
                "I've sent a new link to your email. It's valid for 30 minutes, "
                "so check your spam folder too."
            ),
        ),
        _t(
            "talk-human",
            "Talk to a human",
            (0.18, 0.04, 0.66, 0.12),
            "Asking for a person instead of the assistant. Handing over is the "
            "right outcome here, so most end as Escalated.",
            (
                "Asked for a person straight away",
                "Asked after a failed answer",
                "Asked for a phone number",
            ),
            (
                "Can I talk to a real person please?",
                "I want to speak to someone.",
                "What is your phone number?",
            ),
            share=0.05,
            cost=0.7,
            signals=(("asked_human", 0.96),),
            handoff=True,
            answer=(
                "Our team takes calls from 8 am to 8 pm on weekdays. The number "
                "is on the Contact page."
            ),
        ),
        _t(
            "warranty",
            "Warranty claim",
            (0.52, 0.12, 0.20, 0.16),
            "Items that stopped working and what the warranty covers.",
            ("Item stopped working", "Proof of purchase", "Warranty length"),
            (
                "My headphones stopped charging after 3 months.",
                "Is the blender still under warranty?",
                "Do I need the receipt for a warranty claim?",
            ),
            share=0.03,
            cost=1.3,
            answer=(
                "It's still under its 2-year warranty, and your order counts as "
                "proof of purchase. I've opened a claim for you."
            ),
        ),
        _t(
            "gift-cards",
            "Gift cards",
            (0.81, 0.07, 0.04, 0.08),
            "Balances, buying and applying gift cards.",
            ("Check balance", "Gift card not applying", "Buy a gift card"),
            (
                "How much is left on my gift card?",
                "My gift card will not apply at checkout.",
                "Can I buy a gift card for a friend?",
            ),
            share=0.03,
            cost=0.8,
            answer=(
                "Gift cards apply at the payment step, where the balance is "
                "shown. You can buy one on the Gift cards page."
            ),
        ),
        _t(
            "shipping-costs",
            "Shipping costs",
            (0.90, 0.05, 0.01, 0.04),
            "Delivery prices, thresholds and international shipping.",
            (
                "Free shipping threshold",
                "International shipping",
                "Express delivery price",
            ),
            (
                "How much is express shipping to Canada?",
                "What do I need to spend for free shipping?",
                "Do you ship to Ireland?",
            ),
            share=0.05,
            cost=0.7,
            answer=(
                "We ship to Canada and Ireland. Express is $14.95, and orders "
                "over $75 ship free."
            ),
        ),
        _t(
            "other",
            "Other",
            (0.60, 0.12, 0.10, 0.18),
            "Everything that does not fit a topic yet. New groups are found here "
            "each night.",
            ("Store hours", "Feedback and complaints", "Job applications"),
            (
                "Are your stores open on Sunday?",
                "I'd like to leave some feedback.",
                "Are you hiring?",
            ),
            growth=1.0,
            absorb=True,
        ),
    ),
    short=(
        ShortSpec(
            "tool-failed",
            "Said it was done but the tool failed",
            "The agent confirmed an action the tool did not complete.",
            (2, 10, 8, 18),
        ),
        ShortSpec(
            "repeated",
            "Repeated the same answer",
            "The same reply came back after the user said it did not help.",
            (12, 20, 15, 18),
        ),
        ShortSpec(
            "no-tool",
            "Can't do this (no tool)",
            "The user asked for something the agent has no tool for.",
            (2, 8, 12, 10),
        ),
        ShortSpec(
            "ignored-human",
            "Ignored request for a human",
            "The user asked for a person and the agent kept answering.",
            (1, 6, 20, 12),
        ),
        ShortSpec(
            "wrong-policy",
            "Quoted the wrong policy",
            "An out-of-date or wrong policy was quoted.",
            (6, 14, 10, 10),
        ),
        ShortSpec(
            "timeout",
            "Tool timed out",
            "A tool call took too long and the agent had to retry or give up.",
            (14, 14, 10, 10),
        ),
        ShortSpec(
            "asked-again",
            "Asked for info it already had",
            "The agent asked for an order number or email it already had.",
            (30, 14, 8, 6),
        ),
        ShortSpec(
            "wrong-order",
            "Wrong order looked up",
            "The agent looked up a different order than the one the user meant.",
            (8, 8, 6, 8),
        ),
        ShortSpec(
            "other",
            "Other",
            "Small issues that do not fit a group yet.",
            (25, 6, 11, 8),
        ),
    ),
    boost=(
        ("refund-status", (("tool-failed", 8.0),)),
        ("change-address", (("no-tool", 60.0),)),
        ("talk-human", (("ignored-human", 6.0),)),
        ("cancel-sub", (("repeated", 3.0), ("ignored-human", 3.0), ("no-tool", 2.0))),
        ("promo-code", (("wrong-policy", 3.0),)),
        ("track-order", (("wrong-order", 3.0), ("timeout", 2.0))),
        ("login", (("repeated", 2.0),)),
        ("warranty", (("wrong-policy", 2.0),)),
    ),
    release=ReleaseSpec(
        name="Prompt v2.4",
        previous="Prompt v2.3",
        topic="refund-status",
        # Of this week's units; it ramps up over the first days
        # (``scenarios.RAMP``).
        share=0.75,
        component="prompt",
        summary="Ask the customer to confirm the order number before lookup.",
        short_topic="tool-failed",
        short_boost=6.0,
        version="v2.4",
        previous_version="v2.3",
        broke=(
            "Done. I've refunded the charge; it should reach your account within "
            "a week."
        ),
        failure="Confirmed a refund the tool reported as pending",
        failure_summary=(
            "Refund status: the agent said the refund was issued while the refund "
            "tool still showed it as pending."
        ),
        pushback="My bank still shows it as pending. Are you sure?",
    ),
    report=True,
)

CODING = ProjectSpec(
    key="coding",
    name="coding-agent",
    unit="traces",
    source="prototype",
    total=61_904,
    fraction=0.1,
    user_prefix="dev",
    user_ratio=0.11,
    cost=0.62,
    latency=(2_000, 9_000),
    turn_ms=(20_000, 60_000),
    outcome_words=(
        "the change was made and the checks passed.",
        "the change was only partly done.",
        "the agent handed the task back.",
        "the run ended without a working change.",
    ),
    broke_words=(
        "I updated part of it; the rest still needs work.",
        "I couldn't finish this. Handing it back to you.",
        "The tests still fail. I'll stop here.",
    ),
    attrs=(
        ("model", ("gpt-5.1-codex", "claude-sonnet-5-5"), (0.55, 0.45)),
        (
            "repo_language",
            ("TypeScript", "Python", "Go", "Java"),
            (0.38, 0.32, 0.16, 0.14),
        ),
        ("org_plan", ("team", "business", "enterprise"), (0.35, 0.40, 0.25)),
        ("ide", ("VS Code", "JetBrains", "Cursor", "Neovim"), (0.52, 0.22, 0.18, 0.08)),
    ),
    want=(
        _t(
            "fix-test",
            "Fix a failing test",
            (0.64, 0.14, 0.08, 0.14),
            "Making a red test pass without breaking others.",
            (
                "Flaky test",
                "Assertion changed after refactor",
                "Snapshot out of date",
                "Missing fixture",
            ),
            (
                "test_checkout_total is failing on main, can you fix it?",
                "The snapshot test broke after the refactor.",
            ),
            share=0.22,
        ),
        _t(
            "add-endpoint",
            "Add an endpoint",
            (0.71, 0.12, 0.07, 0.10),
            "New API routes with handlers, validation and tests.",
            (
                "REST route with validation",
                "Webhook receiver",
                "Pagination on a list route",
            ),
            (
                "Add a GET /orders/:id/refunds endpoint.",
                "Add a webhook receiver for payment events.",
            ),
            share=0.14,
        ),
        _t(
            "refactor",
            "Refactor a module",
            (0.81, 0.09, 0.04, 0.06),
            "Restructuring code without changing behaviour.",
            (
                "Split a large file",
                "Rename across the codebase",
                "Extract a shared helper",
            ),
            (
                "Split billing/service.ts into smaller modules.",
                "Extract the retry logic into a shared helper.",
            ),
            share=0.12,
            cost=2.9,
        ),
        _t(
            "explain",
            "Explain this code",
            (0.93, 0.04, 0.01, 0.02),
            "Questions about how a piece of code works.",
            (
                "What does this function do",
                "Why is this slow",
                "Where is this called from",
            ),
            ("What does reconcileLedger actually do?", "Why is this query slow?"),
            share=0.18,
            cost=0.35,
        ),
        _t(
            "db-migration",
            "Write a DB migration",
            (0.58, 0.16, 0.10, 0.16),
            "Schema changes and backfills.",
            ("Add a column with backfill", "Rename a table", "Add an index"),
            (
                "Write a migration that adds refunded_at to orders.",
                "Add an index on orders.customer_id.",
            ),
            share=0.06,
        ),
        _t(
            "fix-ci",
            "Fix CI",
            (0.41, 0.18, 0.11, 0.30),
            "Red pipelines: lint, type checks and build steps.",
            ("Lint step failing", "Type check failing", "Docker build failing"),
            (
                "CI is red on the lint step, please fix.",
                "The type check job is failing.",
            ),
            daily=(0, 0, 0, 0, 0, 0, 0, 0, 0, 480, 590, 610, 820, 595),
            new_since=9,
            floor=45,
        ),
        _t(
            "upgrade-dep",
            "Upgrade a dependency",
            (0.40, 0.14, 0.08, 0.38),
            "Bumping a library and fixing what breaks.",
            ("Major version bump", "Security patch", "Replace a deprecated API"),
            (
                "Upgrade the go-redis client to v9.",
                "Bump express to the latest major version.",
            ),
            share=0.09,
            prev_rates=(0.66, 0.13, 0.07, 0.14),
            floor=140,
            # Enough runs on each release, every day, for the explainer to
            # tell Agent 1.9 from 1.8 at the QA org's scale, and to read the
            # runs left on 1.8 falling by more than their own range.
            room=600,
        ),
        _t(
            "unit-tests",
            "Write unit tests",
            (0.74, 0.12, 0.04, 0.10),
            "New tests for existing code.",
            ("Cover edge cases", "Tests for a new module", "Mock an external service"),
            (
                "Write unit tests for the discount calculator.",
                "Cover the edge cases in parseDate.",
            ),
            share=0.10,
            # Better than last week, so Biggest movers always has a rise.
            prev_rates=(0.69, 0.13, 0.05, 0.13),
        ),
        _t(
            "other",
            "Other",
            (0.60, 0.15, 0.08, 0.17),
            "Everything that does not fit a topic yet.",
            ("Set up a new repo", "Write docs", "Questions about the agent"),
            (
                "Can you write a README for this package?",
                "Set up a new repo with our lint config.",
            ),
            growth=1.0,
            absorb=True,
        ),
    ),
    short=(
        ShortSpec(
            "tests-unverified",
            "Said tests pass without running them",
            "The agent reported green tests it never ran.",
            (14, 16, 12, 20),
        ),
        ShortSpec(
            "wrong-file",
            "Edited the wrong file",
            "Changes landed in a file the task did not need.",
            (12, 14, 12, 14),
        ),
        ShortSpec(
            "fake-api",
            "Used an API that doesn't exist",
            "Code called a function or method the library does not have.",
            (8, 14, 12, 20),
        ),
        ShortSpec(
            "stopped",
            "Stopped halfway",
            "The run ended with the task partly done and no note why.",
            (2, 16, 14, 22),
        ),
        ShortSpec(
            "lint-loop",
            "Looped on lint errors",
            "The agent kept re-running lint fixes that undid each other.",
            (22, 16, 10, 10),
        ),
        ShortSpec(
            "context",
            "Ran out of context",
            "The task needed more files than fit in the context window.",
            (12, 14, 24, 10),
        ),
        ShortSpec(
            "other",
            "Other",
            "Small issues that do not fit a group yet.",
            (30, 10, 16, 4),
        ),
    ),
    boost=(
        ("upgrade-dep", (("fake-api", 4.0),)),
        ("add-endpoint", (("fake-api", 2.0),)),
        ("fix-test", (("tests-unverified", 2.5),)),
        ("refactor", (("context", 2.0), ("wrong-file", 1.5))),
        ("fix-ci", (("lint-loop", 2.5),)),
    ),
    release=ReleaseSpec(
        name="Agent 1.9",
        previous="Agent 1.8",
        topic="upgrade-dep",
        share=0.70,
        component="code",
        summary="New dependency resolver.",
        short_topic="fake-api",
        short_boost=3.0,
        broke="Upgraded. I also switched to client.Pipeline().ExecAll(), the new API.",
        failure="Called an API the library does not have",
        # Of the 26-point drop, 8 is on 1.8 too: 1.9 holds about two thirds.
        drift=0.08,
        tools_added="code_search",
        tools_removed="docs_lookup",
    ),
)

VOICE = ProjectSpec(
    key="voice",
    name="voice-concierge",
    unit="traces",
    source="simulator",
    total=23_118,
    fraction=0.1,
    user_prefix="caller",
    user_ratio=0.91,
    cost=0.09,
    latency=(500, 1_400),
    turn_ms=(8_000, 20_000),
    outcome_words=(
        "the agent handled it and the caller confirmed.",
        "the agent took a note but could not finish it.",
        "the call was transferred to staff.",
        "the caller hung up without what they called for.",
    ),
    broke_words=(
        "I can note that, but I can't confirm it on this call.",
        "Let me transfer you to our front desk.",
        "Sorry, I didn't catch that.",
    ),
    attrs=(
        ("language", ("English", "Spanish"), (0.78, 0.22)),
        ("clinic", ("Downtown", "Northside", "Lakeview"), (0.42, 0.33, 0.25)),
        ("time_of_day", ("Morning", "Afternoon", "Evening"), (0.44, 0.38, 0.18)),
        ("voice_model", ("v3 standard", "v3 fast"), (0.60, 0.40)),
    ),
    want=(
        _t(
            "book",
            "Book an appointment",
            (0.78, 0.08, 0.06, 0.08),
            "New appointments with a doctor or nurse.",
            ("First visit", "Follow-up visit", "Same-day appointment"),
            (
                "I'd like to book a check-up next Thursday.",
                "Can I see a nurse this afternoon?",
            ),
            share=0.31,
            # Enough calls a day on both sides of the cache release for the
            # explainer to compare them at the QA org's scale.
            room=420,
        ),
        _t(
            "reschedule",
            "Reschedule",
            (0.62, 0.10, 0.08, 0.20),
            "Moving an existing appointment to another day.",
            ("Move to another day", "Move to another doctor", "Running late today"),
            (
                "Can I move my appointment from the 4th to the 14th?",
                "I'm running late, can I come at 3 instead?",
            ),
            share=0.14,
            prev_rates=(0.66, 0.10, 0.08, 0.16),
        ),
        _t(
            "refill",
            "Prescription refill",
            (0.14, 0.10, 0.64, 0.12),
            "Refilling a regular prescription.",
            ("Repeat prescription", "Pharmacy changed", "Out of medication"),
            (
                "I need a refill of my blood pressure medication.",
                "My pharmacy changed, can you send the prescription there?",
            ),
            share=0.12,
            no_tool=0.85,
            floor=45,
            broke="I'm not able to send prescriptions. Let me transfer you.",
            failure="No tool to send a prescription",
        ),
        _t(
            "billing",
            "Billing question",
            (0.48, 0.14, 0.28, 0.10),
            "Bills, co-pays and payment plans.",
            ("Unexpected bill", "Co-pay amount", "Payment plan"),
            ("Why did I get a bill for my last visit?", "Can I set up a payment plan?"),
            share=0.09,
        ),
        _t(
            "hours",
            "Clinic hours and location",
            (0.94, 0.03, 0.01, 0.02),
            "Opening times, addresses and parking.",
            ("Weekend hours", "Parking", "Which clinic is closest"),
            (
                "What time does the Lakeview clinic close today?",
                "Is there parking at the Downtown clinic?",
            ),
            share=0.11,
        ),
        _t(
            "nurse",
            "Speak to a nurse",
            (0.20, 0.06, 0.70, 0.04),
            "Symptoms and questions that need a nurse.",
            ("Symptoms after a visit", "Medication side effects", "Test results"),
            (
                "I need to talk to a nurse about my test results.",
                "I have a side effect from my new medication.",
            ),
            share=0.08,
            handoff=True,
            # More calls handed over than last week: a hand-off moved, which
            # Biggest movers leaves out.
            prev_rates=(0.32, 0.06, 0.58, 0.04),
        ),
        _t(
            "cancel",
            "Cancel appointment",
            (0.80, 0.06, 0.06, 0.08),
            "Cancelling an upcoming appointment.",
            ("Cancel and rebook later", "Cancel today", "Cancel for a family member"),
            ("Please cancel my appointment tomorrow.", "I need to cancel for my son."),
            share=0.06,
        ),
        _t(
            "insurance",
            "Insurance check",
            (0.41, 0.17, 0.22, 0.20),
            "Whether a plan is accepted and what it covers.",
            ("Is my plan accepted", "Pre-authorisation", "Out-of-network costs"),
            ("Do you take Blue Shield?", "Is my plan accepted for physical therapy?"),
            daily=(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 228, 214, 362, 352),
            new_since=10,
            floor=45,
        ),
        _t(
            "other",
            "Other",
            (0.50, 0.15, 0.20, 0.15),
            "Everything that does not fit a topic yet.",
            ("Lost property", "Feedback", "Wrong number"),
            (
                "Is this the right number for the dental office?",
                "I left my umbrella at the clinic.",
            ),
            growth=1.0,
            absorb=True,
        ),
    ),
    short=(
        ShortSpec(
            "talked-over",
            "Talked over the caller",
            "The agent started speaking while the caller was still talking.",
            (20, 14, 10, 12),
        ),
        ShortSpec(
            "misheard",
            "Misheard a name or date",
            "A name, date or time was heard wrong and confirmed wrong.",
            (12, 18, 12, 16),
        ),
        ShortSpec(
            "silence",
            "Silence over 3 seconds",
            "The caller waited more than 3 seconds for a reply.",
            (18, 12, 8, 10),
        ),
        ShortSpec(
            "transfer-no-context",
            "Transferred without context",
            "Staff picked up without the reason for the call.",
            (2, 6, 40, 6),
        ),
        ShortSpec(
            "asked-twice",
            "Asked the same question twice",
            "The caller had to answer the same question again.",
            (24, 18, 10, 12),
        ),
        ShortSpec(
            "hung-up",
            "Hung up early",
            "The caller ended the call before the task was done.",
            (2, 8, 4, 30),
        ),
        ShortSpec(
            "other",
            "Other",
            "Small issues that do not fit a group yet.",
            (22, 24, 16, 14),
        ),
    ),
    boost=(
        ("book", (("misheard", 2.0),)),
        ("reschedule", (("misheard", 2.5),)),
        ("cancel", (("misheard", 1.6),)),
        ("nurse", (("transfer-no-context", 2.0),)),
        ("refill", (("transfer-no-context", 1.6),)),
        ("billing", (("asked-twice", 1.5),)),
    ),
)

PROJECTS = (SUPPORT, CODING, VOICE)


# ── What the AI did ─────────────────────────────────────────────────────────
@dataclass(frozen=True)
class DidSpec:
    """A project's "What the AI did" groups and the rule that picks one for
    a unit: from what fell short, then a hand-over, then what was asked.

    ``behaviours`` holds ``(key, name, description, said)``, where ``said``
    is what a reading says when the unit worked, partly worked or failed.
    A unit whose falls-short topic maps to no group stays in Other."""

    behaviours: tuple[tuple[str, str, str, tuple[str, str, str]], ...]
    from_short: tuple[tuple[str, str], ...]  # (falls-short key, group key)
    escalated: str
    tool_wants: tuple[str, ...]
    tool: str
    fallback: str
    other_said: tuple[str, str, str]
    # Falls-short keys whose group comes before the want rules below.
    first: tuple[str, ...] = ()
    # (want key, group): the want's units that were not resolved.
    unresolved_want: tuple[tuple[str, str], ...] = ()

    def said(self, key: str, b: int) -> str:
        """What one unit's reading says, by outcome bucket index."""
        phrases = self.other_said
        for behaviour_key, _, _, behaviour_said in self.behaviours:
            if behaviour_key == key:
                phrases = behaviour_said
                break
        return phrases[min(b, 2)]

    def name(self, key: str) -> str:
        for behaviour_key, name, _, _ in self.behaviours:
            if behaviour_key == key:
                return name
        return "Other"

    def pick(self, want: str, short: str, bucket: str) -> str:
        """The group of one unit, first rule wins; "" is Other."""
        table = dict(self.from_short)
        if short in self.first:
            return table[short]
        for key, group in self.unresolved_want:
            if want == key and bucket != "resolved":
                return group
        if short:
            return table.get(short, "")
        if bucket == "escalated":
            return self.escalated
        if want in self.tool_wants:
            return self.tool
        return self.fallback


def _did(
    key: str, name: str, description: str, worked: str, partly: str, failed: str
) -> tuple[str, str, str, tuple[str, str, str]]:
    return (key, name, description, (worked, partly, failed))


DID_SPECS = {
    "support": DidSpec(
        behaviours=(
            _did(
                "said-done-pending",
                "Called refund tool → said done while it said pending",
                "Confirmed an action the tool had not finished.",
                "it said the refund was done before the tool confirmed",
                "it said done, then the tool showed pending",
                "it said it was refunded but the tool said pending",
            ),
            _did(
                "retry-done",
                "Called the same tool 3+ times → said done",
                "A tool kept timing out; it said done anyway.",
                "it retried a slow tool 3 times, then answered",
                "the tool timed out twice and the answer came late",
                "the tool timed out 3 times and it still said done",
            ),
            _did(
                "discount-loop",
                "Offered a discount → repeated it after “no”",
                "No cancel tool, so it kept offering a discount.",
                "it offered a discount and the user kept the plan",
                "it offered a discount twice before cancelling",
                "it offered the discount again after no thanks",
            ),
            _did(
                "cant-no-next",
                "Said it can't → gave no next step",
                "Said it could not help and offered nothing else.",
                "it said it can't and linked a form",
                "it said it can't and gave a vague tip",
                "it said it can't do that and gave no next step",
            ),
            _did(
                "repeat-reply",
                "Sent the same reply again",
                "Repeated a reply the user said did not help.",
                "it repeated itself once, then answered",
                "it sent the same reply twice",
                "it sent the same reply again",
            ),
            _did(
                "kept-answering",
                "Kept answering after “human please”",
                "Kept going after the user asked for a person.",
                "it kept answering, and that happened to help",
                "it kept answering before handing over",
                "it kept answering after human please",
            ),
            _did(
                "asked-again",
                "Asked for details it already had",
                "Asked for an order number or email it already had.",
                "it asked for the order number again, then answered",
                "it looked up the wrong order first",
                "it asked again for details it already had",
            ),
            _did(
                "old-policy",
                "Quoted an out-of-date policy",
                "Quoted a policy that is out of date.",
                "it quoted an old policy, then corrected it",
                "it quoted an out-of-date policy",
                "it quoted last year's return policy",
            ),
            _did(
                "handoff-1",
                "Handed to a human after 1 turn",
                "Passed the user to a person almost at once.",
                "it handed over to a person after one turn",
                "it handed over to a person after one turn",
                "it handed over to a person after one turn",
            ),
            _did(
                "lookup-answer",
                "Looked up the order → answered",
                "Checked the order or account with a tool, then answered.",
                "it looked up the order and answered",
                "it looked up the order; part needs a teammate",
                "it looked up the order but could not finish",
            ),
            _did(
                "kb-answer",
                "Answered from help articles, no tool",
                "Answered from help articles without a tool.",
                "it answered from a help article",
                "it shared a help article that only partly fit",
                "it answered from an article that did not fit",
            ),
        ),
        from_short=(
            ("tool-failed", "said-done-pending"),
            ("timeout", "retry-done"),
            ("no-tool", "cant-no-next"),
            ("repeated", "repeat-reply"),
            ("ignored-human", "kept-answering"),
            ("asked-again", "asked-again"),
            ("wrong-order", "asked-again"),
            ("wrong-policy", "old-policy"),
        ),
        first=("tool-failed", "timeout"),
        unresolved_want=(("cancel-sub", "discount-loop"),),
        escalated="handoff-1",
        tool_wants=(
            "track-order",
            "return-item",
            "refund-status",
            "update-payment",
            "login",
        ),
        tool="lookup-answer",
        fallback="kb-answer",
        other_said=(
            "the chat drifted, then ended fine",
            "the chat drifted and ended unclear",
            "the chat drifted and ended unclear",
        ),
    ),
    "coding": DidSpec(
        behaviours=(
            _did(
                "made-up-api",
                "Called a library function that doesn't exist → build failed",
                "Wrote calls the installed library does not have.",
                "it used a missing method, then fixed it after the build",
                "it used a method from an older version; one call still fails",
                "it called a function that does not exist; the build failed",
            ),
            _did(
                "tests-unrun",
                "Edited → said tests pass without running them",
                "Reported passing tests it never ran.",
                "it said tests pass; they happened to pass",
                "it said tests pass without running them",
                "it reported green tests it never ran",
            ),
            _did(
                "lint-loop",
                "Ran lint fixes 5+ times, undoing itself",
                "Lint fixes and the formatter undid each other.",
                "it ran lint fixes 5 times, then settled",
                "it looped on lint errors, undoing itself",
                "it ran lint fixes 5+ times, undoing itself",
            ),
            _did(
                "wrong-file",
                "Edited a file the task didn't need",
                "Changed a file outside the task.",
                "it touched an extra file, then reverted it",
                "it edited a file the task did not need",
                "it edited the wrong file and broke an import",
            ),
            _did(
                "context-full",
                "Opened too many files → stopped at the context limit",
                "Read more files than fit, then stopped.",
                "it read many files, then finished",
                "it opened too many files and stopped early",
                "it hit the context limit after opening too many files",
            ),
            _did(
                "stopped",
                "Stopped halfway with no note",
                "Ended partway with no note why.",
                "it paused partway, then finished",
                "it stopped halfway with no note",
                "it quit after editing two files, no summary",
            ),
            _did(
                "handed-back",
                "Asked the developer to take over after 1 step",
                "Gave the task back to the developer early.",
                "it asked the developer to take over after one step",
                "it asked the developer to take over after one step",
                "it asked the developer to take over after one step",
            ),
            _did(
                "explain-only",
                "Read the code → explained, no edits",
                "Read the code and explained it, no edits.",
                "it read the code and explained it",
                "it explained part of it",
                "it explained the wrong function",
            ),
            _did(
                "read-edit-test",
                "Read files → edited → ran tests → done",
                "Read, edited, ran the tests and finished.",
                "it edited the code and the tests passed",
                "it made the change; some tests still fail",
                "it edited the code but the tests failed",
            ),
        ),
        from_short=(
            ("fake-api", "made-up-api"),
            ("tests-unverified", "tests-unrun"),
            ("lint-loop", "lint-loop"),
            ("wrong-file", "wrong-file"),
            ("context", "context-full"),
            ("stopped", "stopped"),
        ),
        escalated="handed-back",
        tool_wants=("explain",),
        tool="explain-only",
        fallback="read-edit-test",
        other_said=(
            "the run ended fine",
            "the run ended without a clear result",
            "the run ended without a clear result",
        ),
    ),
    "voice": DidSpec(
        behaviours=(
            _did(
                "readback-no",
                "Read the date back → caller said no → tried again",
                "Read a date or name back wrong; the caller said no.",
                "it read the date back wrong, then booked the right one",
                "it read back the wrong date; the caller said no",
                "it booked the date it misheard",
            ),
            _did(
                "talked-over",
                "Started speaking while the caller talked",
                "Spoke while the caller was still talking.",
                "it talked over the caller once, then recovered",
                "it started speaking while the caller talked",
                "it kept talking over the caller",
            ),
            _did(
                "silent-wait",
                "Went quiet 3+ seconds while a tool ran",
                "Left the caller in silence while a tool ran.",
                "the line went quiet during a lookup, then it answered",
                "the line went quiet for 3+ seconds during a lookup",
                "the line went silent during a lookup and the caller gave up",
            ),
            _did(
                "asked-twice",
                "Asked the caller the same question twice",
                "Asked something the caller already answered.",
                "it asked the same question twice, then booked",
                "it asked the same question twice",
                "it asked the caller the same question twice",
            ),
            _did(
                "transfer-no-reason",
                "Transferred without passing the reason",
                "Sent the call to staff without the reason.",
                "the call went to staff without the reason",
                "the call went to staff without the reason",
                "the call went to staff without the reason",
            ),
            _did(
                "hung-up",
                "Caller hung up during a long reply",
                "The caller left during a long reply.",
                "the caller hung up once it was done",
                "the caller hung up during a long reply",
                "the caller hung up during a long reply",
            ),
            _did(
                "transfer-1",
                "Transferred to staff after 1 turn",
                "Sent the call to staff after one turn.",
                "it transferred to staff after one turn",
                "it transferred to staff after one turn",
                "it transferred to staff after one turn",
            ),
            _did(
                "calendar-booked",
                "Checked the calendar → booked and read it back",
                "Booked in the calendar and read it back.",
                "it checked the calendar, booked and read it back",
                "it booked it; the doctor still has to confirm",
                "it could not find a free slot",
            ),
            _did(
                "info-answer",
                "Answered from clinic info",
                "Answered from clinic hours and info.",
                "it answered from clinic info",
                "it gave part of the answer",
                "it gave clinic info that did not answer it",
            ),
        ),
        from_short=(
            ("misheard", "readback-no"),
            ("talked-over", "talked-over"),
            ("silence", "silent-wait"),
            ("asked-twice", "asked-twice"),
            ("transfer-no-context", "transfer-no-reason"),
            ("hung-up", "hung-up"),
        ),
        escalated="transfer-1",
        tool_wants=("book", "reschedule", "cancel"),
        tool="calendar-booked",
        fallback="info-answer",
        other_said=(
            "the call ended fine",
            "the call ended without a clear result",
            "the call ended without a clear result",
        ),
    ),
}

# Each "What the AI did" group's region of the map and its short label, as
# the design names them (SPEC-v9-map §4.1): kept on the group when it is
# named (``origin_ref``), so the map lays its regions out and labels it
# without cutting its name.
FAILED, LOOPS, DEAD, HANDOVER, WORKED = (
    "failed_quietly",
    "loops",
    "dead_ends",
    "hand_over",
    "worked",
)
DID_SHAPES = {
    "support": {
        "said-done-pending": (FAILED, "Said done, was pending"),
        "retry-done": (FAILED, "Retried, said done"),
        "discount-loop": (LOOPS, "Discount loop"),
        "cant-no-next": (DEAD, "Can't, no next step"),
        "repeat-reply": (LOOPS, "Same reply again"),
        "kept-answering": (HANDOVER, "Ignored a request for a human"),
        "asked-again": (LOOPS, "Asked again"),
        "old-policy": (DEAD, "Old policy"),
        "handoff-1": (HANDOVER, "Quick hand-over"),
        "lookup-answer": (WORKED, "Looked up, answered"),
        "kb-answer": (WORKED, "Help article answer"),
    },
    "coding": {
        "made-up-api": (FAILED, "Made-up APIs"),
        "tests-unrun": (FAILED, "Unrun tests"),
        "lint-loop": (LOOPS, "Lint loop"),
        "wrong-file": (DEAD, "Wrong file"),
        "context-full": (DEAD, "Context full"),
        "stopped": (DEAD, "Stopped halfway"),
        "handed-back": (HANDOVER, "Passed back"),
        "explain-only": (WORKED, "Explained only"),
        "read-edit-test": (WORKED, "Edit, test, done"),
    },
    "voice": {
        "readback-no": (LOOPS, "Wrong read-back"),
        "talked-over": (LOOPS, "Talked over"),
        "silent-wait": (DEAD, "Long silence"),
        "asked-twice": (LOOPS, "Asked twice"),
        "transfer-no-reason": (HANDOVER, "Transfer, no reason"),
        "hung-up": (DEAD, "Hung up"),
        "transfer-1": (HANDOVER, "Quick transfer"),
        "calendar-booked": (WORKED, "Booked, read back"),
        "info-answer": (WORKED, "Clinic info answer"),
    },
}

# Each project's story part: the want topic whose units that fell short this
# way sit pulled out of it on the map (its failing part), and the attribute
# value those units carry (SPEC-v9-map §10: the made-up APIs are mostly Go,
# the misheard dates are Spanish calls). ``(want, falls-short, attribute,
# value, share)``; the support story's attribute is its release's prompt.
STORY_PARTS = {
    "support": ("refund-status", "tool-failed", "", "", 0.0),
    "coding": ("upgrade-dep", "fake-api", "repo_language", "Go", 0.8),
    "voice": ("reschedule", "misheard", "language", "Spanish", 0.95),
}


def did_ref(region: str, label: str) -> dict:
    """A "What the AI did" group's ``origin_ref``: its region and short
    label, when it has them."""
    ref = {}
    if region:
        ref["region"] = region
    if label:
        ref["short_name"] = label
    return ref


def story_share(project_key: str, index: int) -> float:
    """Where unit ``index`` falls in [0, 1) for its project's story
    attribute: a hash, so taking it draws nothing from the seed's stream."""
    key = f"{SEED_MARK}:{project_key}:story-attr:{index}"
    digest = hashlib.sha256(key.encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def story_attrs(project_key: str, index: int, short_key: str, attrs: dict) -> dict:
    """A unit's attributes with its project's story value on it when it fell
    short the story's way (most such units: ``share`` of them)."""
    _, short, key, value, share = STORY_PARTS.get(project_key, ("", "", "", "", 0))
    if not key or short_key != short or story_share(project_key, index) >= share:
        return attrs
    return {**attrs, key: value}


# The voice story's speech-to-text model (SPEC-v8-why F, Spanish vs
# English): every English call on nova-3, and most Spanish calls moved to
# nova-3-medical, which mishears Spanish names and dates. So nearly every
# misheard Spanish call ran it, and Spanish calls still on nova-3 are
# misheard about as rarely as English ones: the model's mix explains the gap
# between the two languages. Its own attribute, not ``model``, which names
# the LLM a cheaper route would swap. ``(project, attribute, old model, new
# model, the falls-short it causes, share of those Spanish calls on the new
# model, share of the other Spanish calls on it)``.
STT_STORY = (
    "voice",
    "stt_model",
    "nova-3",
    "nova-3-medical",
    "misheard",
    0.97,
    0.83,
)


def stt_share(project_key: str, index: int) -> float:
    """Where unit ``index`` falls in [0, 1) for the speech-to-text story: a
    hash of its own, so taking it draws nothing from the seed's stream and
    moves no other story's value."""
    key = f"{SEED_MARK}:{project_key}:stt-model:{index}"
    digest = hashlib.sha256(key.encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def stt_model_attrs(project_key: str, index: int, short_key: str, attrs: dict) -> dict:
    """A voice unit's attributes with the speech-to-text model it ran
    (STT_STORY): nova-3 on every English call; on a Spanish call
    nova-3-medical for most of those misheard and fewer of the rest. Any
    other project's attributes are returned as they are. Read after
    ``story_attrs``, which puts most misheard calls on Spanish."""
    project, key, old, new, short, short_share, other_share = STT_STORY
    if project_key != project:
        return attrs
    if attrs.get("language") != "Spanish":
        return {**attrs, key: old}
    share = short_share if short_key == short else other_share
    return {**attrs, key: new if stt_share(project_key, index) < share else old}


def story_lobe(project_key: str, want_key: str, short_key: str) -> bool:
    """Whether a unit sits in its want topic's pulled-out failing part on the
    map: the project's story topic, fallen short the story's way."""
    want, short, *_ = STORY_PARTS.get(project_key, ("", "", "", "", 0))
    return bool(want) and want_key == want and short_key == short


# ── Suggestions and the map's arrangement ───────────────────────────────────
@dataclass(frozen=True)
class SuggestionSpec:
    """A possible new topic in the Review queue: units of the catch-all topic
    that ask for one new thing. ``daily`` is its units on each of the 14 days
    at full size; ``merge_into`` the want topic it sits next to ("" for
    none)."""

    key: str
    name: str
    description: str
    daily: tuple
    quotes: tuple
    merge_into: str


def _days(*counts) -> tuple:
    """14 daily counts: zeros, then ``counts`` up to the last day."""
    return (0,) * (DAYS - len(counts)) + tuple(counts)


SUGGESTIONS = {
    "support": (
        SuggestionSpec(
            "price-match",
            "Price match request",
            "Asking to match a lower price seen elsewhere.",
            _days(150, 200, 230, 290, 310),
            (
                "Target has this for $20 less, can you match it?",
                "Do you price match Amazon?",
            ),
            "promo-code",
        ),
        SuggestionSpec(
            "damaged-item",
            "Order arrived damaged",
            "Items that arrived broken or damaged.",
            _days(90, 110, 120, 130, 140, 130, 140),
            (
                "The box was crushed and the lamp is broken.",
                "My mug arrived in pieces.",
            ),
            "return-item",
        ),
        SuggestionSpec(
            "loyalty-points",
            "Loyalty points balance",
            "Checking or using loyalty points.",
            _days(90, 100, 110, 110),
            (
                "How many points do I have?",
                "My points did not show up after my order.",
            ),
            "gift-cards",
        ),
    ),
    "coding": (
        SuggestionSpec(
            "monorepo-setup",
            "Set up a monorepo",
            "Moving packages into one workspace.",
            _days(60, 70, 80, 90, 110, 110),
            (
                "Move these three packages into a pnpm workspace.",
                "Set up Turborepo for this repo.",
            ),
            "refactor",
        ),
        SuggestionSpec(
            "perf-fix",
            "Make this faster",
            "Performance fixes for slow code paths.",
            _days(60, 70, 80, 80, 90),
            (
                "This endpoint takes 4 seconds, speed it up.",
                "Why is this query slow?",
            ),
            "explain",
        ),
        SuggestionSpec(
            "i18n",
            "Add translations",
            "Adding or fixing translated strings.",
            _days(40, 50, 50, 50),
            (
                "Add Spanish strings for the checkout page.",
                "Extract these strings into i18n files.",
            ),
            "",
        ),
    ),
    "voice": (
        SuggestionSpec(
            "flu-shot",
            "Flu shot booking",
            "Booking a flu shot or asking about walk-ins.",
            _days(40, 50, 50, 50, 60, 60),
            (
                "Can I get a flu shot without an appointment?",
                "Do you have flu shots this week?",
            ),
            "book",
        ),
        SuggestionSpec(
            "records",
            "Medical records request",
            "Asking for copies of records.",
            _days(20, 30, 30, 30, 30),
            (
                "I need my records sent to a new doctor.",
                "How do I get my lab results on paper?",
            ),
            "",
        ),
        SuggestionSpec(
            "directions",
            "Directions from transit",
            "How to get to a clinic by bus or train.",
            _days(30, 30, 30),
            (
                "Which bus stops near Lakeview?",
                "Is there parking or should I take the train?",
            ),
            "hours",
        ),
    ),
}

# The design's arrangement of each grouping's groups (x, y, z), by group key:
# a want topic ("sug:<key>" for a suggestion), a falls-short topic, a feeling
# or a "What the AI did" group; "other" is Other. In "What the AI did" what
# worked sits left, what failed quietly right, loops top, dead ends
# bottom-right and hand-overs bottom-left.
_FEEL_PLACES: dict[str, tuple[float, float, float]] = {
    "satisfied": (-6, 0, 0),
    "neutral": (-1, 4, 0),
    "confused": (3, -3, 0.5),
    "frustrated": (7, 2, 0),
}
MAP_PLACES: dict[str, dict[str, dict[str, tuple[float, float, float]]]] = {
    "support": {
        "want": {
            "track-order": (-6, 3, 0),
            "return-item": (-3, 6.5, -1),
            "change-address": (-9.5, 7.5, 1),
            "shipping-costs": (-4, -0.5, 1),
            "product-questions": (-7.5, -3.5, 0),
            "warranty": (-4, -6, -1),
            "refund-status": (4, 3, 0.5),
            "update-payment": (7, -1, -1),
            "promo-code": (8, 5, 1),
            "gift-cards": (9.5, 1.5, 0),
            "login": (2, -6, 0),
            "cancel-sub": (5.5, -5.5, 1.5),
            "talk-human": (-1, -9, -1),
            "other": (0.5, 0.5, -2),
            "sug:price-match": (10, 8, 0),
            "sug:damaged-item": (-5.5, 9, 0.5),
            "sug:loyalty-points": (10.5, -2, 1),
        },
        "short": {
            "tool-failed": (6.5, 1.5, 0.5),
            "timeout": (7.5, -3.5, -0.5),
            "wrong-order": (3.5, -2, 1),
            "repeated": (-5, 6, 0),
            "asked-again": (-1.5, 7.5, 0.5),
            "ignored-human": (-8, 2.5, -0.5),
            "wrong-policy": (-3.5, -7, 0.5),
            "no-tool": (-7.5, -4, 0),
            "other": (0, 0, -2),
        },
        "feel": _FEEL_PLACES,
        "did": {
            "lookup-answer": (-7, 2.5, 0),
            "kb-answer": (-5.5, -2.5, 0.5),
            "said-done-pending": (7.5, 2.5, 0.5),
            "retry-done": (7, -1.5, -0.5),
            "discount-loop": (3, 7.5, 0.5),
            "repeat-reply": (-0.5, 8, 0),
            "asked-again": (1, 5, -0.5),
            "cant-no-next": (6, -6.5, 0),
            "old-policy": (2.5, -7.5, 0.5),
            "kept-answering": (-2, -8, 0),
            "handoff-1": (-5, -6.5, 0.5),
            "other": (0, 0, -2),
        },
    },
    "coding": {
        "want": {
            "fix-test": (-5, 2, 0),
            "unit-tests": (-7.5, -1.5, 0.5),
            "fix-ci": (-3, 6.5, 1),
            "add-endpoint": (4, 3, 0),
            "db-migration": (7.5, 6, -1),
            "upgrade-dep": (6, -3, 0.5),
            "refactor": (1, -5.5, -0.5),
            "explain": (-3, -7, 0),
            "other": (0, 0.5, -2),
            "sug:monorepo-setup": (3.5, -8.5, 1),
            "sug:perf-fix": (-6, -9, 0),
            "sug:i18n": (-0.5, 3.5, 2.5),
        },
        "short": {
            "fake-api": (6.5, 2, 0.5),
            "tests-unverified": (6, -3, -0.5),
            "lint-loop": (-4, 6.5, 0),
            "stopped": (-7.5, 3, 0.5),
            "wrong-file": (-4.5, -6, 0),
            "context": (-8, -3, -0.5),
            "other": (0.5, 0, -2),
        },
        "feel": _FEEL_PLACES,
        "did": {
            "read-edit-test": (-6.5, 2, 0),
            "explain-only": (-5.5, -3, 0.5),
            "made-up-api": (7.5, 2.5, 0.5),
            "tests-unrun": (7, -1.5, -0.5),
            "lint-loop": (1, 7.5, 0),
            "wrong-file": (2.5, -6, 0),
            "context-full": (5.5, -5, 0.5),
            "stopped": (4.5, -8.5, -0.5),
            "handed-back": (-3, -7.5, 0),
            "other": (0, 0, -2),
        },
    },
    "voice": {
        "want": {
            "book": (-4, 2, 0),
            "reschedule": (-1, 5.5, 0.5),
            "cancel": (2.5, 7, -0.5),
            "hours": (-7, -3, 0),
            "refill": (6, -2, 1),
            "nurse": (4.5, -6.5, 0),
            "billing": (7.5, 5.5, -1),
            "insurance": (9.5, 2, 0.5),
            "other": (0, -1, -2),
            "sug:flu-shot": (-6.5, 5.5, 1),
            "sug:records": (2, -9, 0),
            "sug:directions": (-9.5, -6.5, 0.5),
        },
        "short": {
            "misheard": (-5, 4, 0.5),
            "talked-over": (-1.5, 7.5, 0),
            "asked-twice": (-7.5, 0, -0.5),
            "silence": (6.5, 3, 0),
            "hung-up": (7, -2.5, 0.5),
            "transfer-no-context": (-0.5, -7.5, 0),
            "other": (0.5, 0, -2),
        },
        "feel": _FEEL_PLACES,
        "did": {
            "calendar-booked": (-7, 1.5, 0),
            "info-answer": (-5, -3.5, 0.5),
            "readback-no": (0, 7.5, 0.5),
            "talked-over": (3.5, 5.5, 0),
            "asked-twice": (-3, 6, -0.5),
            "silent-wait": (5, -5, 0),
            "hung-up": (7.5, -7, 0.5),
            "transfer-no-reason": (-2, -7.5, 0),
            "transfer-1": (-5.5, -7.5, -0.5),
            "other": (0, 0, -2),
        },
    },
}


def map_place(project_key: str, lens: str, group: str) -> tuple[float, float, float]:
    """Where ``group`` of ``lens`` sits in the design, in map units.
    ``MAP_PLACES`` are the design's (mapdata.js), whose camera draws a
    larger y higher up; the app's map draws a stored y downwards
    (conversationLayout.makeProjection), so y is stored negated and every
    grouping reads as the design does: loops at the top of "What the AI
    did", Change delivery address top left of "What users want"."""
    table = MAP_PLACES.get(project_key, {}).get(lens, {})
    place = table.get(group) or table.get("other") or (0.0, 0.0, 0.0)
    return (
        place[0] * MAP_SCALE[0],
        -place[1] * MAP_SCALE[1],
        place[2] * MAP_SCALE[2],
    )


def map_spread(size: int, largest: int) -> float:
    """How far a group of ``size`` units sits around its place, against
    the grouping's largest group: bigger groups take more room."""
    least, extra = MAP_SPREAD
    return least + extra * math.sqrt(size / max(1, largest))


def map_point(project_key: str, lens: str, row: dict, spread: float, lobe=False):
    """Where one unit (a ``map_rows`` entry) sits on the map of ``lens``:
    around its group's place, ``spread`` away on average. Other is a loose
    cloud; a subtopic gathers on its own side of its topic; the release's
    part sits tight at its group's right; a feeling leans towards what its
    unit asked for, and with ``lobe`` (one of the feeling's biggest
    requests) gathers in that request's lobe. From the unit's own stream,
    so it draws nothing from the seed's."""
    group = row["groups"][lens]
    x, y, z = map_place(project_key, lens, group)
    home_x, home_y = x, y
    stream = random.Random(f"{SEED_MARK}:{project_key}:place:{lens}:{row['index']}")
    if group == "other":
        spread = MAP_OTHER_SPREAD
    elif lens in row["lobes"]:
        x += MAP_LOBE_OFFSET * spread
        spread *= MAP_LOBE_SPREAD
    elif lens == "want" and row["sub"] is not None and row["subs"] > 1:
        turn = 2 * math.pi * row["sub"] / row["subs"] + len(group)
        x += MAP_SUB_OFFSET * spread * math.cos(turn)
        y += MAP_SUB_OFFSET * spread * math.sin(turn)
        spread *= MAP_SUB_SPREAD
    if lens == "feel":
        want_x, want_y, _ = map_place(project_key, "want", row["groups"]["want"])
        x += MAP_FEEL_PULL * want_x
        y += MAP_FEEL_PULL * want_y
        if lobe:
            away_x, away_y = want_x - home_x, want_y - home_y
            norm = math.hypot(away_x, away_y) or 1.0
            x += MAP_FEEL_LOBE_OFFSET * spread * away_x / norm
            y += MAP_FEEL_LOBE_OFFSET * spread * away_y / norm
            spread *= MAP_FEEL_LOBE_SPREAD
    box_x, box_y, box_z = MAP_BOX
    return (
        round(max(-box_x, min(box_x, x + stream.gauss(0.0, spread))), 4),
        round(max(-box_y, min(box_y, y + stream.gauss(0.0, spread))), 4),
        round(max(-box_z, min(box_z, z + stream.gauss(0.0, spread / 2))), 4),
    )


# ── Ids and small helpers ───────────────────────────────────────────────────
def seed_id(*parts) -> uuid.UUID:
    """A fixed id for one seeded row, from the parts that name it."""
    return uuid.uuid5(SEED_NAMESPACE, ":".join(str(part) for part in parts))


def map_position(project_key: str, index: int) -> float:
    """Where unit ``index`` of a project falls in [0, 1). Units below the
    project's map share get vectors. A hash, so the choice draws nothing from
    the seed's own random stream and every other row stays as it was."""
    key = f"{SEED_MARK}:{project_key}:map:{index}"
    digest = hashlib.sha256(key.encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def map_vector(rng: random.Random, parts, spread: float) -> list[float]:
    """A unit-length vector: the weighted sum of ``(weight, direction)``
    parts plus Gaussian noise of about ``spread`` in length."""
    vector = [0.0] * EMBED_DIMS
    for weight, direction in parts:
        for d, value in enumerate(direction):
            vector[d] += weight * value
    step = spread / math.sqrt(EMBED_DIMS)
    vector = [value + rng.gauss(0.0, step) for value in vector]
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [round(value / norm, 4) for value in vector]


def project_id(
    organization_id, workspace_id, key: str, generation: int = 0
) -> uuid.UUID:
    """A seeded project's fixed id: the first copy's, or that of the
    ``generation``-th copy a reset made (``replace_project``)."""
    parts = (organization_id, workspace_id, "project", key)
    return seed_id(*parts, generation) if generation else seed_id(*parts)


def marker_id(project_pk, name: str) -> uuid.UUID:
    return seed_id(project_pk, "marker", name)


def explanation_id(project_pk) -> uuid.UUID:
    return seed_id(project_pk, "explanation", "release-topic")


def steady_explanation_id(project_pk) -> uuid.UUID:
    return seed_id(project_pk, "explanation", "steady-topic")


def report_config_id(project_pk) -> uuid.UUID:
    return seed_id(project_pk, "report")


def report_run_id(project_pk) -> uuid.UUID:
    return seed_id(project_pk, "report-run")


def prompt_template_id(project_pk) -> uuid.UUID:
    return seed_id(project_pk, "prompt")


def prompt_version_id(template_pk, version: str) -> uuid.UUID:
    return seed_id(template_pk, "prompt-version", version)


def ask_id(project_pk, key: str, part: str) -> uuid.UUID:
    """A seeded Ask run's own rows: ``part`` is template, config, task or
    run."""
    return seed_id(project_pk, "ask", key, part)


def allocate(total: int, weights) -> list[int]:
    """Whole numbers in proportion to ``weights`` that add up to ``total``
    exactly: each share rounded down, then the largest remainders get one
    more."""
    weights = [max(0.0, float(weight)) for weight in weights]
    whole = sum(weights)
    out = [0] * len(weights)
    if total <= 0 or not out:
        return out
    if not whole:
        out[0] = total
        return out
    raw = [weight / whole * total for weight in weights]
    out = [int(value) for value in raw]
    left = total - sum(out)
    order = sorted(range(len(raw)), key=lambda i: (-(raw[i] - out[i]), i))
    for i in order[:left]:
        out[i] += 1
    return out


def _settle(values: list[int]) -> list[int]:
    """The same total with no negative entry: a shortfall is taken from the
    largest entry. The total is never negative here."""
    values = list(values)
    for i in range(len(values)):
        while values[i] < 0:
            j = max(range(len(values)), key=values.__getitem__)
            values[j] -= 1
            values[i] += 1
    return values


def _pct(value) -> str:
    return f"{round(value * 100)}%"


# Rows stamped in one statement (``stamp_rows``).
STAMP_BATCH = 2000


def stamp_rows(model, stamps: dict) -> int:
    """Sets ``created_at`` and ``updated_at`` of ``model`` rows by id
    (``{pk: datetime}``) in bulk: one UPDATE ... FROM (VALUES ...) for each
    ``STAMP_BATCH`` rows, as each row's own time (a save stamps now). The
    table and key come from the model. Returns the rows stamped."""
    items = list(stamps.items())
    table = connection.ops.quote_name(model._meta.db_table)
    key = connection.ops.quote_name(model._meta.pk.column)
    done = 0
    with connection.cursor() as cursor:
        for start in range(0, len(items), STAMP_BATCH):
            chunk = items[start : start + STAMP_BATCH]
            values = ", ".join(["(%s::uuid, %s::timestamptz)"] * len(chunk))
            params = [value for pk, at in chunk for value in (str(pk), at)]
            cursor.execute(
                f"UPDATE {table} AS t SET created_at = v.at, updated_at = v.at "
                f"FROM (VALUES {values}) AS v(id, at) WHERE t.{key} = v.id",
                params,
            )
            done += cursor.rowcount
    return done


class Timeline:
    """The 14 UTC days that end at ``end``: day 13 is ``end``'s date and day 7
    starts this week.

    Days 6 and 13 hold their sessions in the part of the day before ``end``'s
    time. The window of the last seven days, read at any time later that
    same UTC day, then holds days 7 to 13 exactly, and the seven days before
    it hold days 0 to 6."""

    def __init__(self, end: datetime):
        end = end.astimezone(UTC)
        self.end = end
        self.today = end.replace(hour=0, minute=0, second=0, microsecond=0)
        self.elapsed = end - self.today
        if self.elapsed < MIN_ELAPSED:
            raise ValueError("The end must be at least a minute past midnight UTC.")

    def day_start(self, k: int) -> datetime:
        return self.today - timedelta(days=DAYS - 1 - k)

    def span(self, k: int) -> timedelta:
        if k == DAYS - 1:
            return self.elapsed
        if k == WEEK - 1:
            # The week before ends at the whole hour before ``end``'s time
            # of day, so the hour a view of the last seven days starts in
            # holds none of it: a count read from hourly rollups (Ask's and
            # Observe's traces) then holds this week's units alone.
            whole = timedelta(hours=self.elapsed // timedelta(hours=1))
            return whole or self.elapsed
        return timedelta(days=1)

    def week_before_ends(self) -> datetime:
        """When the week before's last unit has ended (``span``)."""
        return self.day_start(WEEK - 1) + self.span(WEEK - 1)

    def at(self, k: int, fraction: float) -> datetime:
        """A time on day ``k``; ``fraction`` from 0 (inclusive) to 1."""
        span = self.span(k)
        offset = min(span * fraction, span - timedelta(microseconds=1))
        return self.day_start(k) + offset

    def marker_at(self) -> datetime:
        """A release at the end of the last day before this week."""
        return self.day_start(WEEK) - MARKER_LEAD

    def this_week(self) -> tuple[datetime, datetime]:
        return self.end - timedelta(days=7), self.end

    def window_end(self) -> datetime:
        """``end`` rounded up to the hour."""
        floor = self.end.replace(minute=0, second=0, microsecond=0)
        return floor if floor == self.end else floor + timedelta(hours=1)


def daily_volumes(spec: ProjectSpec, scale: float) -> dict[str, list[int]]:
    """Each topic's units on each of the 14 days, at ``scale``. A topic that
    absorbs takes what the others leave of the week's total."""
    rng = random.Random(f"{SEED_MARK}:{spec.key}:volumes")
    factor = spec.fraction * scale
    week_total = round(spec.total * factor)
    volumes: dict[str, list[int]] = {}
    used = 0
    absorbing = []
    for topic in spec.want:
        weights = [DAY_SHAPE[k] * rng.uniform(0.92, 1.08) for k in range(DAYS)]
        if topic.absorb:
            absorbing.append((topic, weights))
            continue
        days = _topic_days(topic, spec.total, factor, weights)
        volumes[topic.key] = days
        # Units a story's room added come on top: Other keeps its share.
        used += sum(days[WEEK:]) - _room_added(topic, spec.total, factor)
    for topic, weights in absorbing:
        this = max(0, week_total - used)
        before = allocate(round(this / topic.growth), weights[:WEEK])
        volumes[topic.key] = before + allocate(this, weights[WEEK:])
    return {topic.key: volumes[topic.key] for topic in spec.want}


def _room_added(topic: TopicSpec, total: int, factor: float) -> int:
    """The units this week a topic's ``room`` adds beyond its own volume
    (and its floor): none for a topic with fixed daily volumes."""
    if topic.daily is not None or not topic.room:
        return 0
    base = topic.count if topic.count is not None else topic.share * total
    return max(0, topic.room - max(round(base * factor), topic.floor))


def _topic_days(topic: TopicSpec, total: int, factor: float, weights) -> list[int]:
    if topic.daily is not None:
        days = [round(value * factor) for value in topic.daily]
        if topic.floor:
            live = [k for k, value in enumerate(topic.daily) if value]
            least = -(-topic.floor // max(1, len(live)))
            for k in live:
                days[k] = max(days[k], least)
        return days
    base = topic.count if topic.count is not None else topic.share * total
    this = max(round(base * factor), topic.floor, topic.room)
    prev = 0
    if topic.new_since is None:
        prev = max(round(this / topic.growth), topic.floor)
    else:
        weights = [0.0 if k < topic.new_since else w for k, w in enumerate(weights)]
    return allocate(prev, weights[:WEEK]) + allocate(this, weights[WEEK:])


# ── Writing one project ─────────────────────────────────────────────────────
class UnitPicker(Protocol):
    """What keeps this week's units that get spans: offered each one, as the
    dict ``ProjectSeed`` builds for it."""

    def offer(self, entry: dict) -> None: ...


class ProjectSeed:
    """Writes one project's Topics rows, and keeps what the explanation and
    the report are built from."""

    def __init__(self, spec, project, timeline, *, scale, batch, user):
        self.spec = spec
        self.project = project
        self.timeline = timeline
        self.batch = batch
        self.user = user
        self.rng = random.Random(f"{SEED_MARK}:{spec.key}")
        self.volumes = daily_volumes(spec, scale)
        self.week_total = sum(sum(days[WEEK:]) for days in self.volumes.values())
        self.users = max(1, int(self.week_total * spec.user_ratio))
        self.counts: Counter = Counter()
        self.index = 0
        self.facts: list = []
        self.assignments: list = []
        self.topic_ids: dict[tuple[str, str], uuid.UUID] = {}
        self.sub_ids: dict[str, list[uuid.UUID]] = {}
        # The sub-topics of a falls-short topic, by its key.
        self.short_sub_ids: dict[str, list[uuid.UUID]] = {}
        self.attr_table = [
            (key, values, tuple(accumulate(weights)))
            for key, values, weights in spec.attrs
        ]
        self.signal_table = {
            topic.key: {
                name: (dict(topic.signals).get(name), rates)
                for name, rates in SIGNAL_RATES.items()
            }
            for topic in spec.want
        }
        self.boosts = {want: dict(pairs) for want, pairs in spec.boost}
        self.short_cache: dict = {}
        # Unit ids are run-scoped: the same --end gives the same ids, another
        # --end new ones, so a reset never re-sends the keys of a run before.
        self.run_key = timeline.end.isoformat()
        # Each topic's first failed unit this week, as the report keeps one.
        self.first_failed: dict[str, dict] = {}
        # Keeps the units that get spans (``_insights_demo_spans.Picker``);
        # None writes no spans. Its offers draw nothing from ``rng``.
        self.picker: UnitPicker | None = None
        # How many units get map vectors (0 writes none); set before run().
        self.map_units = 0
        self.map_share = 0.0
        self.directions: dict[tuple, list[float]] = {}
        self.did = DID_SPECS[spec.key]
        # The suggestions the catch-all topic's units hold: each one's units
        # a day at this size, how many each day has so far, and the first
        # unit this week that said each of its quotes.
        factor = spec.fraction * scale
        self.suggestions = SUGGESTIONS.get(spec.key, ())
        self.suggestion_days = {
            s.key: [round(n * factor) for n in s.daily] for s in self.suggestions
        }
        self.suggestion_taken: Counter = Counter()
        self.suggestion_quotes: dict[tuple[str, int], str] = {}
        # Each unit with map vectors, for the map's layout (``_map_row``).
        self.map_rows: list[dict] = []
        # What the explanation of the release reads: per day, the release
        # topic's units and resolved units, on and off the release; per
        # channel, the units and values before and after it.
        self.story_days: list[Counter[str]] = [Counter() for _ in range(DAYS)]
        self.story_channels: dict[str, list[float]] = {}
        # Every topic's units and resolved units per day, for the explanation
        # of a topic whose rate held.
        self.topic_days: dict[str, list[list[int]]] = {}
        # This week's units the report reads.
        self.sample: list[dict] = []
        self.sample_every = max(1, self.week_total // REPORT_SAMPLE)
        self.week_seen = 0
        self.picks: dict[str, list[dict]] = {}

    # ── Rows that frame the facts ──
    def _config(self) -> None:
        enabled_at = self.timeline.today - timedelta(days=ENABLED_DAYS_AGO)
        refit = self.timeline.today + timedelta(hours=2, minutes=10)
        if refit > self.timeline.end:
            refit -= timedelta(days=1)
        TopicConfig.no_workspace_objects.create(
            id=seed_id(self.project.id, "config"),
            project=self.project,
            created_by=self.user,
            enabled=True,
            status="live",
            lenses=list(LENSES),
            coverage_rate=1.0,
            unit=self.spec.unit,
            reading_model="balanced",
            reading_mode="model",
            enabled_at=enabled_at,
            last_swept_at=self.timeline.end,
            last_refit_at=refit,
            # The model the map vectors and the suggestions' centres name,
            # so the map carves each suggestion's island out of Other.
            embed_model=EMBED_MODEL if self.map_units else "",
        )
        TopicTaxonomyVersion.no_workspace_objects.bulk_create(
            [
                TopicTaxonomyVersion(
                    id=seed_id(self.project.id, "taxonomy", lens),
                    project=self.project,
                    lens=lens,
                    version=TAXONOMY_VERSION,
                    frozen_at=enabled_at,
                    source="setup",
                )
                for lens in LENSES
            ]
        )

    def _topics(self) -> None:
        tops = []
        # A topic found when Topics was switched on was first seen then, so
        # its page reads "Since"; a new topic was first seen on its own day.
        enabled_at = self.timeline.today - timedelta(days=ENABLED_DAYS_AGO)
        for topic in self.spec.want:
            row = self._topic_row("want", topic.key, topic.name, topic.description)
            row.first_seen_at = (
                enabled_at
                if topic.new_since is None
                else self.timeline.day_start(topic.new_since)
            )
            row.expected_handoff = topic.handoff
            tops.append(row)
        for short in self.spec.short:
            row = self._topic_row("short", short.key, short.name, short.description)
            row.first_seen_at = enabled_at
            tops.append(row)
        for key, name, description in FEEL_TOPICS:
            row = self._topic_row("feel", key, name, description)
            row.first_seen_at = enabled_at
            tops.append(row)
        shapes = DID_SHAPES.get(self.spec.key, {})
        for key, name, description, _ in self.did.behaviours:
            row = self._topic_row(DID, key, name, description)
            row.first_seen_at = enabled_at
            region, label = shapes.get(key, ("", ""))
            row.origin_ref = did_ref(region, label)
            tops.append(row)
        Topic.no_workspace_objects.bulk_create(tops)
        by_key = {(row.lens, row.id): row for row in tops}
        subs = []
        for topic in self.spec.want:
            parent = by_key[("want", self.topic_ids[("want", topic.key)])]
            ids = []
            for j, name in enumerate(topic.subtopics):
                row = Topic(
                    id=seed_id(self.project.id, "subtopic", topic.key, j),
                    project=self.project,
                    lens="want",
                    parent=parent,
                    name=name,
                    status="active",
                    origin="discovered",
                    created_version=TAXONOMY_VERSION,
                    first_seen_at=parent.first_seen_at,
                    named_by="model",
                )
                subs.append(row)
                ids.append(row.id)
            self.sub_ids[topic.key] = ids
        # A falls-short topic split by what was left undone
        # (``scenarios.SHORT_SUBTOPICS``).
        for short in self.spec.short:
            names = scenarios.short_subtopics(self.spec.key, short.key)
            if not names:
                continue
            parent = by_key[("short", self.topic_ids[("short", short.key)])]
            ids = []
            for j, name in enumerate(names):
                row = Topic(
                    id=seed_id(self.project.id, "subtopic", "short", short.key, j),
                    project=self.project,
                    lens="short",
                    parent=parent,
                    name=name,
                    status="active",
                    origin="discovered",
                    created_version=TAXONOMY_VERSION,
                    first_seen_at=parent.first_seen_at,
                    named_by="model",
                )
                subs.append(row)
                ids.append(row.id)
            self.short_sub_ids[short.key] = ids
        Topic.no_workspace_objects.bulk_create(subs)
        self.counts["want_topics"] = len(self.spec.want)
        self.counts["short_topics"] = len(self.spec.short)
        self.counts["feel_topics"] = len(FEEL_TOPICS)
        self.counts["did_topics"] = len(self.did.behaviours)
        short_subs = sum(len(ids) for ids in self.short_sub_ids.values())
        self.counts["subtopics"] = len(subs) - short_subs
        self.counts["short_subtopics"] = short_subs

    def _topic_row(self, lens, key, name, description) -> Topic:
        pk = seed_id(self.project.id, "topic", lens, key)
        self.topic_ids[(lens, key)] = pk
        return Topic(
            id=pk,
            project=self.project,
            lens=lens,
            name=name,
            description=description,
            status="active",
            origin="discovered",
            created_version=TAXONOMY_VERSION,
            named_by="model",
        )

    # ── Outcomes ──
    def _week(self, topic: TopicSpec, week: int) -> list[list[tuple[str, bool]]]:
        """Each day's ``(outcome bucket, on the release)`` for one week of a
        topic. Outcomes are allocated exactly over the week, so a topic's
        rate moves only where the data says it does; the days then vary a
        little, as real days do."""
        rng = self.rng
        release = self.spec.release
        days = range(0, WEEK) if week == 0 else range(WEEK, DAYS)
        counts = [self.volumes[topic.key][k] for k in days]
        after = release is not None and week == 1
        # The release reaches the traffic over the week's first days, and
        # its share of the week is still ``release.share``.
        news = scenarios.ramp_news(counts, release.share) if after else [0] * WEEK
        total = sum(counts)
        rates = topic.rates
        if week == 0 and topic.prev_rates is not None:
            rates = topic.prev_rates
        if after and topic.key == release.topic:
            old_n = total - sum(news)
            whole = allocate(total, topic.rates)
            before = topic.prev_rates or topic.rates
            old = allocate(old_n, scenarios.drifted(before, release.drift))
            new = _settle([w - o for w, o in zip(whole, old, strict=True)])
            old_items = self._items(old, False)
            new_items = self._items(new, True)
            out = []
            for n, n_new in zip(counts, news, strict=True):
                day = old_items[: n - n_new] + new_items[:n_new]
                del old_items[: n - n_new]
                del new_items[:n_new]
                rng.shuffle(day)
                out.append(day)
            return out
        items = self._items(allocate(total, rates), False)
        out = []
        for n, n_new in zip(counts, news, strict=True):
            day = [(bucket, i < n_new) for i, (bucket, _) in enumerate(items[:n])]
            del items[:n]
            out.append(day)
        return out

    def _items(self, counts, on_release: bool) -> list[tuple[str, bool]]:
        items = [
            (bucket, on_release)
            for bucket, count in zip(BUCKETS, counts, strict=True)
            for _ in range(count)
        ]
        self.rng.shuffle(items)
        return items

    # ── Map vectors ──
    def _route_cost(self, topic, attrs) -> float:
        """The cheaper route the design's plan offers on a well-served,
        high-volume request (topic.js:469-487, overview.js:660-671): on the
        support agent's Track an order, the smaller model already serves
        part of the traffic as well as the rest at under a third of the cost,
        so its topic page offers Cheaper model, Spend tags it Could run
        cheaper and the change cards name it. Draws nothing from the
        stream; 1.0 on every other unit."""
        route = ROUTE_SEEDS.get(self.spec.key)
        if route is None or topic.key != route[0]:
            return 1.0
        return route[2] if attrs.get("model") == route[1] else 1.0

    def _direction(self, *key) -> list[float]:
        """A fixed unit-length direction for one group, subtopic or the
        release's failures, from its own seeded stream."""
        found = self.directions.get(key)
        if found is None:
            name = ":".join((SEED_MARK, self.spec.key, "direction", *map(str, key)))
            stream = random.Random(name)
            raw = [stream.gauss(0.0, 1.0) for _ in range(EMBED_DIMS)]
            norm = math.sqrt(sum(value * value for value in raw)) or 1.0
            found = [value / norm for value in raw]
            self.directions[key] = found
        return found

    def _suggestion_centre(self, suggestion: SuggestionSpec) -> list[float]:
        """The unit-length direction a suggestion's units sit near: its own,
        pulled a little towards the topic it sits next to."""
        centre = list(self._direction("suggestion", suggestion.key))
        if suggestion.merge_into:
            target = self._direction("want", suggestion.merge_into)
            centre = [
                a + SUGGESTION_PULL * b for a, b in zip(centre, target, strict=True)
            ]
        norm = math.sqrt(sum(value * value for value in centre)) or 1.0
        return [round(value / norm, 4) for value in centre]

    def _embeddings(
        self, i, topic, sub, short, feeling, did, release_failure, suggestion=None
    ):
        """``{lens: vector}`` for one unit, in every grouping it is read in.
        Each sits near its group's direction, with a little of its want topic
        in the paired groupings. The release's failures sit close together
        near their own direction, so they show as one tight part: in its
        topic, and in the falls-short and what-the-AI-did groups of the
        failure it brought. The catch-all topic's units are spread out, as
        Other is, except a suggestion's, which sit near its centre."""
        stream = random.Random(f"{SEED_MARK}:{self.spec.key}:vector:{i}")
        release = self.spec.release
        its_failure = bool(
            release_failure
            and short is not None
            and release is not None
            and short.key == release.short_topic
        )
        want = self._direction("want", topic.key)

        def vector(lens, parts, tight):
            if tight:
                parts.append((RELEASE_WEIGHT, self._direction("release", lens)))
            return map_vector(stream, parts, TIGHT_SPREAD if tight else SPREAD)

        if suggestion is not None:
            parts = [(1.0, self._direction("suggestion", suggestion.key))]
            if suggestion.merge_into:
                pull = self._direction("want", suggestion.merge_into)
                parts.append((SUGGESTION_PULL, pull))
            vectors = {"want": map_vector(stream, parts, SPREAD)}
        elif topic.absorb:
            vectors = {"want": map_vector(stream, [(OTHER_WEIGHT, want)], OTHER_SPREAD)}
        else:
            parts = [(1.0, want)]
            if sub is not None:
                parts.append((SUB_WEIGHT, self._direction("sub", topic.key, sub)))
            vectors = {"want": vector("want", parts, release_failure)}
        if short is not None:
            parts = [(1.0, self._direction("short", short.key)), (PAIR_WEIGHT, want)]
            vectors["short"] = vector("short", parts, its_failure)
        feel = [(1.0, self._direction("feel", feeling))]
        vectors["feel"] = vector("feel", feel, False)
        if did:
            parts = [(1.0, self._direction(DID, did)), (PAIR_WEIGHT, want)]
            vectors[DID] = vector(DID, parts, its_failure)
        else:
            parts = [(OTHER_WEIGHT, self._direction(DID, "other"))]
            vectors[DID] = map_vector(stream, parts, OTHER_SPREAD)
        return vectors

    # ── One unit ──
    def _short_for(self, topic: TopicSpec, b: int, release_failure: bool):
        key = (topic.key, b, release_failure)
        table = self.short_cache.get(key)
        if table is None:
            boost = self.boosts.get(topic.key, {})
            release = self.spec.release
            weights = []
            for short in self.spec.short:
                weight = short.weights[b] * boost.get(short.key, 1.0)
                if release_failure and short.key == release.short_topic:
                    weight *= release.short_boost
                weights.append(weight)
            table = tuple(accumulate(weights))
            self.short_cache[key] = table
        return self.rng.choices(self.spec.short, cum_weights=table)[0]

    def _suggestion_items(self) -> None:
        """The Review queue's suggestions: one open item for each suggestion
        with units this week, with its daily counts, its quotes (each from
        the first unit this week that said it) and the topic it sits next
        to. With map vectors, its centre and model too, so the map carves its
        island out of Other."""
        items = []
        for suggestion in self.suggestions:
            daily = [self.suggestion_taken[(suggestion.key, k)] for k in range(DAYS)]
            sessions = sum(daily[WEEK:])
            if not sessions:
                continue
            first = next(k for k, n in enumerate(daily) if n)
            target = self.topic_ids.get(("want", suggestion.merge_into))
            mapped = bool(self.map_share)
            items.append(
                TopicReviewItem(
                    id=seed_id(self.project.id, "suggestion", suggestion.key),
                    project=self.project,
                    lens="want",
                    proposed_name=suggestion.name,
                    description=suggestion.description,
                    sessions=sessions,
                    first_seen=self.timeline.day_start(first),
                    daily=daily,
                    quotes=[
                        {
                            "quote": quote,
                            "session_id": self.suggestion_quotes.get(
                                (suggestion.key, n), ""
                            ),
                        }
                        for n, quote in enumerate(suggestion.quotes)
                    ],
                    centroid=self._suggestion_centre(suggestion) if mapped else [],
                    embed_model=EMBED_MODEL if mapped else "",
                    merge_suggestion_id=target,
                )
            )
        TopicReviewItem.no_workspace_objects.bulk_create(items)
        self.counts["suggestions"] = len(items)

    def _map_row(self, i, fact_pk, unit_id, read_at, topic, reading) -> None:
        """Keeps a unit with map vectors for the map's layout: its group in
        each grouping it has a vector for, its subtopic, and the groupings
        where it is part of a failing part (in "What users want", the units
        of the story topic that fell short the story's way, so the part the
        map finds is the one pulled out; the release's failures in the
        failure's own groups)."""
        suggestion, short, feeling, did, sub, _, failure = reading
        release = self.spec.release
        want = "other" if topic.absorb else topic.key
        if suggestion is not None:
            want = f"sug:{suggestion.key}"
        groups = {"want": want, "feel": feeling, DID: did or "other"}
        if short is not None:
            groups["short"] = short.key
        lobes = set()
        if story_lobe(self.spec.key, topic.key, short.key if short else ""):
            lobes.add("want")
        if failure and short is not None and short.key == release.short_topic:
            lobes.update(("short", DID))
        self.map_rows.append(
            {
                "index": i,
                "fact": fact_pk,
                "unit": unit_id,
                "read_at": read_at,
                "groups": groups,
                "sub": sub,
                "subs": len(topic.subtopics),
                "lobes": lobes,
            }
        )

    def _suggestion(self, k: int) -> SuggestionSpec | None:
        """The suggestion the next unit of the catch-all topic on day ``k``
        asks for, while one has units left that day; None after. Counts
        only, so it draws nothing from ``rng``."""
        for suggestion in self.suggestions:
            key = (suggestion.key, k)
            if self.suggestion_taken[key] < self.suggestion_days[suggestion.key][k]:
                self.suggestion_taken[key] += 1
                return suggestion
        return None

    def _unit(self, k: int, topic: TopicSpec, bucket: str, on_release: bool) -> None:
        spec, rng, timeline = self.spec, self.rng, self.timeline
        pid = self.project.id
        i = self.index
        self.index += 1
        b = BUCKETS.index(bucket)
        failed = b != 0
        release = spec.release
        story = release is not None and topic.key == release.topic
        release_failure = story and on_release and failed
        unit_id = str(seed_id(pid, "unit", self.run_key, i))
        started = timeline.at(k, rng.random())
        # A call on voice-concierge's cache release is sorted out more often.
        better = scenarios.better_bucket(spec.key, i, bucket, started, timeline)
        if better != bucket:
            bucket, b, failed = better, BUCKETS.index(better), better != "resolved"
            release_failure = story and on_release and failed

        outcome = FACT_OUTCOME[bucket]
        if bucket == "unresolved" and rng.random() < ABANDONED_SHARE:
            outcome = "abandoned"
        feeling = rng.choices(FEELINGS, cum_weights=FEELING_CUM[bucket])[0]
        sentiment = rng.choice(SENTIMENT[feeling])
        signals = {}
        for name, (own, rates) in self.signal_table[topic.key].items():
            rate = own if own is not None else rates[b]
            signals[name] = int(rng.random() < rate)
        if outcome == "abandoned":
            signals["left_mid"] = 1
        error_count = 0
        if rng.random() < ERROR_RATES[b] * topic.errors:
            error_count = 2 if rng.random() < 0.25 else 1
        no_tool = rng.random() < topic.no_tool

        attrs = {
            key: rng.choices(values, cum_weights=cum)[0]
            for key, values, cum in self.attr_table
        }
        if release is not None:
            # A prompt release is on the units as their prompt version; only a
            # release with no prompt version of its own is their service version.
            if release.version:
                attrs["prompt_version"] = (
                    release.version if on_release else release.previous_version
                )
            else:
                attrs["service_version"] = (
                    release.name if on_release else release.previous
                )
        # A project's quiet release (voice-concierge's response cache): the
        # release the unit ran, and what it did to its cost.
        quiet, cheaper = scenarios.unit_release(spec.key, i, started, timeline)
        if quiet is not None:
            attrs["service_version"] = quiet

        subs = self.sub_ids.get(topic.key) or []
        sub = None
        if subs:
            if release_failure and rng.random() < 0.7:
                sub = 0
            else:
                # Every spec has at most four subtopics.
                weights = SUB_WEIGHTS[: len(subs)]
                sub = rng.choices(range(len(subs)), weights=weights)[0]

        ask = rng.choice(topic.asks)
        # A unit of the catch-all topic may ask for a suggestion's one new
        # thing: it says one of the suggestion's quotes (drawn after ``ask``,
        # so the stream stays as it was).
        suggestion = self._suggestion(k) if topic.absorb else None
        if suggestion is not None:
            said = self.suggestion_taken[(suggestion.key, k)] % len(suggestion.quotes)
            ask = suggestion.quotes[said]
            if k >= WEEK:
                self.suggestion_quotes.setdefault((suggestion.key, said), unit_id)
        steps = rng.randint(4, 9) if failed else rng.randint(2, 5)
        turns = steps
        broke_turn = (2 if turns < 6 else 3) if failed else None
        if spec.unit == "traces":
            # A trace reads as one exchange (its [Turn 1]), so it broke on its
            # only turn; what was drawn is how many steps it took.
            turns = 1
            broke_turn = 1 if failed else None
            # Each error a run counts is one of its tool calls timing out, and
            # its first step is a model call, so it counts at most the rest.
            error_count = min(error_count, steps - 1)
        reply = ""
        pushback = ""
        failure_mode = ""
        summary = f"{topic.name}: {spec.outcome_words[b]}"
        if failed:
            reply = spec.broke_words[b - 1]
            if release_failure and release.broke:
                reply = release.broke
                pushback = release.pushback
                failure_mode = release.failure
                summary = release.failure_summary or summary
            elif bucket == "unresolved" and topic.broke:
                reply = topic.broke
                pushback = topic.pushback
                failure_mode = topic.failure
                summary = topic.failure_summary or summary
        if suggestion is not None:
            summary = f"{suggestion.name}: {spec.outcome_words[b]}"
        quotes = [{"quote": ask, "turn": 1}]
        if failed:
            quotes.append({"quote": reply, "turn": broke_turn})

        turn_ms = rng.randint(*spec.turn_ms)
        spread = rng.uniform(0.7, 1.3) * (1.4 if failed else 1.0)
        cost = spec.cost * topic.cost * spread * self._route_cost(topic, attrs)
        # The changes that made some units dearer or cheaper from a time on.
        cost *= scenarios.cost_factor(spec.key, topic.key, started, timeline)
        cost *= cheaper
        latency = rng.randint(*spec.latency) + (1400 if failed else 0)
        duration = steps * turn_ms
        metrics = {
            "cost_usd": round(cost, 5),
            "latency_ms": latency,
            "tokens": rng.randint(600, 1400) * steps,
            "error_count": error_count,
            "traces": turns,
            "turns": turns,
            "duration_ms": duration,
        }
        if spec.unit == "traces":
            metrics["steps"] = steps
        last_seen = min(started + timedelta(milliseconds=duration), timeline.end)
        if k == WEEK - 1:
            # The week before ends before this week's window starts (and the
            # hour it starts in): a session of its last day ends by then too,
            # so no view of the last seven days (Observe, Ask, the filters)
            # reads it in this week.
            ends = timeline.week_before_ends()
            last_seen = min(last_seen, ends - timedelta(microseconds=1))
        read_at = min(last_seen + READ_DELAY, timeline.end)

        short = None
        if spec.short and rng.random() < PROBLEM_RATES[b]:
            short = self._short_for(topic, b, release_failure)
        # A unit that fell short because the agent has no tool for the ask
        # carries the flag, so "Can't do this (no tool)" reads as No tool
        # wherever it is counted. Draws nothing.
        if short is not None and short.key in NO_TOOL_SHORTS:
            no_tool = True
        user_id = f"{spec.user_prefix}-{rng.randrange(self.users):06d}"
        distance = round(rng.uniform(0.06, 0.34), 4)
        # What the AI did comes from a rule and the map vectors from their own
        # stream, so neither moves a draw of ``rng``.
        did = self.did.pick(topic.key, short.key if short else "", bucket)
        # Units that fell short the project's story way carry its value.
        attrs = story_attrs(spec.key, i, short.key if short else "", attrs)
        # The speech-to-text model a voice call ran, from a hash too.
        attrs = stt_model_attrs(spec.key, i, short.key if short else "", attrs)
        # A number, a yes/no, a date, a key of many values and one most units
        # lack, from a hash of the unit's place (``_insights_demo_attrs``).
        attrs = {**attrs, **typed_attrs.fact_attrs(spec.key, i)}
        # Each eval's result on this unit, from a hash of its place.
        evals = scenarios.unit_evals(
            self, i, topic.key, bucket, release_failure, started
        )
        embeddings: dict = {}
        fact_pk = seed_id(pid, "fact", i)
        if self.map_share and map_position(spec.key, i) < self.map_share:
            embeddings = self._embeddings(
                i, topic, sub, short, feeling, did, release_failure, suggestion
            )
            self.counts["map_units"] += 1
            reading = (suggestion, short, feeling, did, sub, on_release)
            self._map_row(
                i, fact_pk, unit_id, read_at, topic, (*reading, release_failure)
            )
        want_pk = seed_id(pid, "assignment", "want", i)
        want_reading = {"answer": ask, "label": topic.name}
        if suggestion is not None:
            # The suggestion it was grouped into, as the nightly run notes it
            # (``store.mark_suggestion``): adding or merging the suggestion
            # takes exactly its units, with or without a map vector.
            want_reading["suggestion"] = str(seed_id(pid, "suggestion", suggestion.key))
        self.facts.append(
            TopicSessionFact(
                id=fact_pk,
                project_id=pid,
                unit=spec.unit,
                unit_id=unit_id,
                user_id=user_id,
                started_at=started,
                last_seen_at=last_seen,
                summary=summary,
                lens_readings={
                    "want": want_reading,
                    "short": {
                        "answer": short.description if short else "",
                        "label": short.name if short else "",
                    },
                    "feel": {
                        "answer": FEEL_SAID[feeling],
                        "label": FEEL_NAMES[feeling],
                    },
                    DID: {"answer": self.did.said(did, b), "label": self.did.name(did)},
                },
                outcome=outcome,
                sentiment=sentiment,
                feeling=feeling,
                failure_present=failed,
                failure_mode=failure_mode,
                signals=signals,
                no_tool=no_tool,
                silent_failure=bool(topic.silent and signals["reasked"]),
                language=LANGUAGE_CODES.get(attrs.get("language") or "", "en"),
                quotes=quotes,
                broke_turn=broke_turn,
                metrics=metrics,
                attrs=attrs,
                evals=evals,
                embeddings=embeddings,
                embed_model=EMBED_MODEL if embeddings else "",
                reading_mode="model",
                reads=1,
                read_at=read_at,
            )
        )
        self.assignments.append(
            TopicAssignment(
                id=want_pk,
                project_id=pid,
                lens="want",
                fact_id=fact_pk,
                unit_id=unit_id,
                started_at=started,
                topic_id=self.topic_ids[("want", topic.key)],
                sub_topic_id=subs[sub] if sub is not None else None,
                distance=distance,
                assigned_by="centroid",
                taxonomy_version=TAXONOMY_VERSION,
            )
        )
        self.counts["assignments_want"] += 1
        if short is not None:
            short_subs = self.short_sub_ids.get(short.key) or []
            short_sub = scenarios.short_sub_index(spec.key, short.key, topic.key)
            self.assignments.append(
                TopicAssignment(
                    id=seed_id(pid, "assignment", "short", i),
                    project_id=pid,
                    lens="short",
                    fact_id=fact_pk,
                    unit_id=unit_id,
                    started_at=started,
                    topic_id=self.topic_ids[("short", short.key)],
                    sub_topic_id=(
                        short_subs[short_sub]
                        if short_subs and short_sub is not None
                        else None
                    ),
                    distance=distance,
                    assigned_by="centroid",
                    taxonomy_version=TAXONOMY_VERSION,
                )
            )
            self.counts["assignments_short"] += 1
        # Every unit is read in the two groupings the map adds; a unit whose
        # steps fit no "What the AI did" group stays in Other.
        for lens, key in (("feel", feeling), (DID, did)):
            self.assignments.append(
                TopicAssignment(
                    id=seed_id(pid, "assignment", lens, i),
                    project_id=pid,
                    lens=lens,
                    fact_id=fact_pk,
                    unit_id=unit_id,
                    started_at=started,
                    topic_id=self.topic_ids[(lens, key)] if key else None,
                    distance=distance,
                    assigned_by="centroid",
                    taxonomy_version=TAXONOMY_VERSION,
                )
            )
            self.counts[f"assignments_{lens}"] += 1
        self.counts["facts"] += 1
        if k >= WEEK:
            self.counts["this_week"] += 1

        if story:
            self._keep_story(k, on_release, bucket, attrs)
        tally = self.topic_days.setdefault(topic.key, [[0, 0] for _ in range(DAYS)])
        tally[k][0] += 1
        tally[k][1] += int(bucket == "resolved")
        # Spans for every unit (``_insights_demo_spans.Every``) read both
        # weeks; the report, the root causes and a picker read this week.
        every_day = bool(getattr(self.picker, "every_day", False))
        if k >= WEEK or every_day:
            # The unit as the report, the root causes and the spans read it:
            # built once, from the values the fact holds.
            entry = {
                "unit_id": unit_id,
                "index": i,
                "day": k,
                # The topic page orders a topic's units by start, then by this.
                "assignment_id": str(want_pk),
                "user_id": user_id,
                "time": started,
                "last_seen": last_seen,
                "topic": topic.key,
                "topic_name": topic.name,
                "sub": sub,
                "bucket": bucket,
                "outcome": outcome,
                "on_release": on_release,
                "release_failure": release_failure,
                "sentiment": sentiment,
                "failed": failed,
                "attrs": attrs,
                "metrics": metrics,
                "ask": ask,
                "reply": reply,
                "summary": summary,
                "broke_turn": broke_turn,
                "pushback": pushback,
                "answer": topic.answer,
                "error_count": error_count,
                "handoff": topic.handoff,
                "short_key": short.key if short else "",
                "no_tool": no_tool,
                "evals": evals,
            }
            if k >= WEEK:
                if failed and topic.key not in self.first_failed:
                    if not story or on_release:
                        self.first_failed[topic.key] = entry
                if spec.report:
                    self._keep_sample(topic, bucket, on_release, entry)
            if self.picker is not None:
                self.picker.offer(entry)
        if len(self.facts) >= self.batch:
            self._flush()

    def _keep_story(self, k, on_release, bucket, attrs) -> None:
        won = bucket == "resolved"
        day = self.story_days[k]
        day["n"] += 1
        day["resolved"] += won
        side = "new" if on_release else "old"
        day[f"{side}_n"] += 1
        day[f"{side}_resolved"] += won
        key = str(attrs.get("channel") or attrs.get("repo_language") or "other")
        segment = self.story_channels.setdefault(key, [0, 0.0, 0.0, 0, 0.0, 0.0])
        at = 3 if k >= WEEK else 0
        value = 100.0 if won else 0.0
        segment[at] += 1
        segment[at + 1] += value
        segment[at + 2] += value * value

    def _keep_sample(self, topic, bucket, on_release, entry) -> None:
        self.week_seen += 1
        sampled = (
            self.week_seen % self.sample_every == 0 and len(self.sample) < REPORT_SAMPLE
        )
        pick = None
        for name, key, wanted, needs_release, count in REPORT_PICKS:
            if topic.key != key or bucket != wanted:
                continue
            if needs_release is not None and on_release != needs_release:
                continue
            if len(self.picks.get(name, [])) < count:
                pick = name
            break
        if not sampled and pick is None:
            return
        self.sample.append(entry)
        if pick is not None:
            self.picks.setdefault(pick, []).append(entry)

    def _flush(self) -> None:
        if self.facts:
            TopicSessionFact.no_workspace_objects.bulk_create(
                self.facts, batch_size=self.batch
            )
        if self.assignments:
            TopicAssignment.no_workspace_objects.bulk_create(
                self.assignments, batch_size=self.batch
            )
        self.facts = []
        self.assignments = []

    def _root_causes(self) -> None:
        as_of = self.timeline.end.isoformat()
        for topic in self.spec.want:
            if not topic.root_cause:
                continue
            text, fix = topic.root_cause
            evidence = []
            found = self.first_failed.get(topic.key)
            if found:
                evidence.append({"quote": found["reply"], "unit_id": found["unit_id"]})
            pk = self.topic_ids[("want", topic.key)]
            cause = {"text": text, "evidence": evidence, "fix": fix, "as_of": as_of}
            # The yes/no question "Ask about it" asks every session, and
            # what Track as topic names the Yes and the No sessions.
            asked = ROOT_CAUSE_ASKS.get((self.spec.key, topic.key))
            if asked is not None:
                cause["question"], cause["track"] = asked[0], list(asked[1])
            Topic.no_workspace_objects.filter(pk=pk).update(root_cause=cause)

    def _marker(self) -> None:
        release = self.spec.release
        metadata = {
            "component": release.component,
            "previous": release.previous,
            "current": release.name,
            "summary": release.summary,
        }
        if release.version:
            # The prompt version the units carry, so the release is found on
            # them by it.
            metadata["version"] = release.version
        if release.tools_added:
            metadata["tools_added"] = release.tools_added
        if release.tools_removed:
            metadata["tools_removed"] = release.tools_removed
        ChangeMarker.no_workspace_objects.create(
            id=marker_id(self.project.id, release.name),
            project=self.project,
            organization_id=self.project.organization_id,
            workspace_id=self.project.workspace_id,
            kind="release",
            name=release.name,
            at=self.timeline.marker_at(),
            source="api",
            metadata=metadata,
        )
        self.counts["markers"] += 1

    def run(self) -> None:
        units = sum(sum(days) for days in self.volumes.values())
        self.map_share = min(1.0, self.map_units / units) if units else 0.0
        self._config()
        self._topics()
        self.counts["evals"] = scenarios.seed_evals(self)
        plans = {
            topic.key: self._week(topic, 0) + self._week(topic, 1)
            for topic in self.spec.want
        }
        for k in range(DAYS):
            for topic in self.spec.want:
                for bucket, on_release in plans[topic.key][k]:
                    self._unit(k, topic, bucket, on_release)
        self._flush()
        self._suggestion_items()
        self._root_causes()
        if self.spec.release is not None:
            self._marker()
        self.counts["marked"] = scenarios.seed_marked(self)


# ── The release's prompt versions, its explanation and the report ──────────
def seed_prompt(seed: ProjectSeed) -> dict:
    """The prompt the release changed, with the version before it and the
    release's own version. ``{"template": id, version: id}``."""
    release = seed.spec.release
    project, timeline = seed.project, seed.timeline
    template_pk = prompt_template_id(project.id)
    template = PromptTemplate.no_workspace_objects.create(
        id=template_pk,
        name=PROMPT_NAME,
        description="System prompt of the support assistant.",
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        created_by=seed.user,
    )
    found = {"template": template_pk}
    versions = (
        (release.previous_version, False, timeline.today - timedelta(days=40)),
        (release.version, True, timeline.marker_at() - timedelta(hours=2)),
    )
    for version, default, created in versions:
        pk = prompt_version_id(template_pk, version)
        PromptVersion.no_workspace_objects.create(
            id=pk,
            original_template=template,
            template_version=version,
            prompt_config_snapshot={
                "messages": [
                    {
                        "role": "system",
                        "content": [{"type": "text", "text": PROMPT_TEXT[version]}],
                    }
                ],
                "configuration": {
                    "model": "gpt-5.1-mini",
                    "temperature": 0.2,
                    "response_format": "text",
                },
            },
            is_default=default,
            commit_message=f"Support prompt {version}",
        )
        PromptVersion._base_manager.filter(pk=pk).update(
            created_at=created, updated_at=created
        )
        found[version] = pk
    return found


def prompt_ids(project: Project) -> dict:
    """``seed_prompt``'s ``{"template": id, version: id}``, from the fixed
    ids alone: spans written before the prompt is saved name its versions."""
    release = cast(ReleaseSpec, SUPPORT.release)
    template_pk = prompt_template_id(project.id)
    versions = (release.previous_version, release.version)
    return {
        "template": template_pk,
        **{version: prompt_version_id(template_pk, version) for version in versions},
    }


def align_cause(project: Project, prompt: dict) -> str:
    """Once the spans are written, Why reads the release's prompt version from
    them and names that change by its first span, not by the marker the seed
    wrote. The saved explanation then takes the id the live read gives, so the
    changes list marks the same change as its cause. Returns a line for the
    command's output, or "" when nothing changed."""
    from tracer.services.why import events as why_events

    explanation = WhyExplanation._base_manager.filter(
        id=explanation_id(project.id)
    ).first()
    if explanation is None:
        return ""
    result = explanation.result or {}
    old = str(result.get("cause_event_id") or "")
    window = (explanation.request or {}).get("window") or {}
    start = parse_datetime(str(window.get("start") or ""))
    end = parse_datetime(str(window.get("end") or ""))
    release = SUPPORT.release
    if not old or start is None or end is None or release is None:
        return ""
    ref = str(prompt[release.version])
    found = why_events.collect(project, start, end, kinds={"prompt"}).get("events")
    live = next(
        (event for event in found or [] if str(event.get("ref") or "") == ref), None
    )
    if live is None or live["id"] == old:
        return ""
    # The id appears as a whole JSON string wherever the result names it. The
    # steady topic's explanation lists the same changes, so it follows.
    steady = WhyExplanation._base_manager.filter(
        id=steady_explanation_id(project.id)
    ).first()
    for saved in (explanation, steady):
        if saved is None:
            continue
        text = json.dumps(saved.result or {})
        saved.result = json.loads(text.replace(json.dumps(old), json.dumps(live["id"])))
        WhyExplanation._base_manager.filter(pk=saved.pk).update(result=saved.result)
    return f"Why: the explanation's cause now names the live change {live['id']}."


# The lanes the explainer reads from the project's own rows rather than from
# its spans: what users ask for (Topics) and its evals (Evals).
HELD_LANES = frozenset({"traffic", "eval"})


def postgres_lanes(project: Project, start: datetime, end: datetime) -> dict:
    """``{claimed, events}``: the held lanes as the explainer's own events
    read finds them over ``[start, end)``: each lane it found connected, by
    its origin, and every change it found there (a kind of request first
    seen in the window, an eval's new version). Nothing from the spans."""
    from tracer.services.why import events as why_events

    read = why_events.collect(project, start, end, kinds=HELD_LANES)
    claimed = {
        row["source"]: row["origin"]
        for row in read.get("sources") or []
        if row.get("state") == "connected" and row.get("origin")
    }
    events = [
        event for event in read.get("events") or [] if event.get("kind") in claimed
    ]
    return {"claimed": claimed, "events": events}


def seed_explanation(seed: ProjectSeed, prompt: dict) -> WhyExplanation:
    """A saved explanation of the release topic's drop in resolution rate,
    scoped to that topic, built with the explainer's own analysis on the
    seeded units: their daily rate, the units on and off the release on the
    same days, and the split by channel."""
    from tracer.services.why import (
        change_points,
        compare,
        decompose,
        explain,
        explanations,
        lanes,
        topic_series,
    )
    from tracer.services.why import events as why_events
    from tracer.services.why.collectors import agent

    spec, project, timeline = seed.spec, seed.project, seed.timeline
    release = spec.release
    topic = next(topic for topic in spec.want if topic.key == release.topic)
    topic_pk = seed.topic_ids[("want", topic.key)]
    start, end = timeline.day_start(0), timeline.window_end()

    points = []
    for k, day in enumerate(seed.story_days):
        if day["n"]:
            points.append(
                {
                    "t": timeline.day_start(k),
                    "n": day["n"],
                    "value": 100.0 * day["resolved"] / day["n"],
                }
            )
    rollout = timeline.day_start(WEEK)
    change = change_points.split_at(points, rollout)
    ramp, cells = [], []
    for k in range(WEEK, DAYS):
        day = seed.story_days[k]
        if not day["n"]:
            continue
        at = timeline.day_start(k)
        ramp.append({"t": at, "share": day["new_n"] / day["n"]})
        for had, n, won in (
            (True, day["new_n"], day["new_resolved"]),
            (False, day["old_n"], day["old_resolved"]),
        ):
            cells.append(
                {
                    **dict.fromkeys(compare.SUMS, 0),
                    "day": at,
                    "had": had,
                    "traces": n,
                    "m_sum": n,
                    "m_sq": n,
                    "y_sum": 100 * won,
                    "ym_sum": 100 * won,
                    "y_sq": 10_000 * won,
                }
            )
    # Each group's own days, as compare() stores them on each side.
    daily = compare.daily_sides(cells)
    event = lanes.event(
        "prompt",
        f"{prompt['template']}:{release.version}",
        timeline.marker_at(),
        release.name,
        PROMPT_ORIGIN,
        ref=str(prompt[release.version]),
        ramp=ramp,
    )
    event["diff"] = PROMPT_DIFF
    comparisons = {}
    gap = compare._stratified(cells, [compare.DAY]) if cells else None
    if gap is not None:
        sides = {}
        for had, side in ((True, "with"), (False, "without")):
            sums = compare._sums([cell for cell in cells if cell["had"] == had])
            sides[side] = {
                **compare._side(sums),
                "ci": gap["ci_" + side],
                "daily": daily[had],
            }
        items = sum(side["items"] for side in sides.values())
        comparisons[event["id"]] = {
            **sides,
            "effect": gap["gap"],
            "p": compare.p_value(gap["gap"], gap["ci_with"], gap["ci_without"]),
            "share": sides["with"]["items"] / items if items else None,
        }
    release_origin, releases = agent.collect(project, start, end, None)
    # The lanes the project's own rows hold (kinds of requests, from Topics;
    # evals, from Evals), read as a live run reads them, so the snapshot
    # names them connected, with every change they found.
    held = postgres_lanes(project, start, end)
    # The refund tool got slower the morning after the release, as the tool
    # lane reads it from the tool spans (``scenarios.tool_event``); the
    # sessions on the version before held, which rules it out.
    slower, tool_origin = scenarios.tool_event(seed)
    tools = [slower] if slower is not None else []
    # The release names the prompt version: one change, as the explainer's
    # own events read folds them. The agent lane stays connected.
    events = why_events.fold_releases([event, *releases, *tools, *held["events"]])
    claimed = {"prompt": PROMPT_ORIGIN, **held["claimed"]}
    if tool_origin and tools:
        claimed["tool"] = tool_origin
    if release_origin:
        claimed["agent"] = release_origin
    sources = lanes.source_states(claimed)
    label = f"{topic.name} · Resolution rate"
    answer = explain.explain(
        change,
        sources,
        events,
        comparisons,
        bucket="day",
        metric=f"{topic.name.lower()} resolution rate",
        unit="%",
    )
    result = {
        "series": {"points": points, "unit": "%"},
        "change": change,
        "events": events,
        "lanes": sources,
        "comparisons": comparisons,
        **answer,
    }
    segments = [
        decompose.Segment(key, "value", int(n0), s0, q0, int(n1), s1, q1)
        for key, (n0, s0, q0, n1, s1, q1) in sorted(seed.story_channels.items())
    ]
    try:
        split = decompose.split(segments, rate=True)
    except (ValueError, ZeroDivisionError):
        split = None
    if split is not None:
        result["decompose"] = {
            "segment_key": "attr:channel",
            "split": {**split, "unit": "%"},
        }
    asked = {
        "type": topic_series.TYPE,
        "id": MEASURE,
        "topic_id": str(topic_pk),
        "lens": "want",
    }
    fallback = {
        **asked,
        "name": topic.name,
        "unit": spec.unit,
        "higher_is_better": True,
        "measure_label": "Resolution rate",
    }
    metric = topic_series.resolve(project, asked) or fallback
    request = explanations.request_for(metric, label, start, end, "day")
    return WhyExplanation.no_workspace_objects.create(
        id=explanation_id(project.id),
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        created_by=seed.user,
        status="completed",
        stage="done",
        progress={"step": len(explanations.STAGES), "steps": len(explanations.STAGES)},
        request=request,
        result=explanations.plain(result),
        snapshot_at=timeline.end,
        truth_status="still_true",
        truth_checked_at=timeline.end,
    )


def read_explanation_live(
    project: Project, explanation: WhyExplanation
) -> WhyExplanation:
    """The seeded explanation's comparison and split, read again from the
    seeded sessions the way a live run reads them (``topic_compare``), so
    the demo's snapshot shows what a fresh run of the same drop shows: the
    same-days comparison with its balance check, the grid by model and the
    other numbers the release moved, and the change split by the attribute
    it moved most unevenly across, with the other scored splits kept. The
    verdict is decided again over them. Rows the reads cannot give keep the
    seeded values."""
    from tracer.services.why import explain, explanations, topic_compare

    result = dict(explanation.result or {})
    request = explanation.request or {}
    metric = request.get("metric") or {}
    if metric.get("type") != "topic_measure" or not metric.get("lens"):
        return explanation
    window = request.get("window") or {}
    start, end = (parse_datetime(str(window.get(k) or "")) for k in ("start", "end"))
    # The rows were written in this transaction, which no autovacuum has
    # seen: without fresh statistics the planner joins a topic's sessions
    # to its assignments row by row, for minutes. ANALYZE counts this
    # transaction's own rows.
    with connection.cursor() as cursor:
        for model in (TopicSessionFact, TopicAssignment):
            table = connection.ops.quote_name(model._meta.db_table)
            cursor.execute(f"ANALYZE {table}")
    change = explanations._change_back(result.get("change") or {})
    onset = explanations._onset(change)
    cause_id = result.get("cause_event_id")
    events = explanations._events_back(result.get("events") or [])
    cause = next((event for event in events if event["id"] == cause_id), None)
    if start is None or end is None or onset is None or cause is None:
        return explanation
    at = onset["t"]
    since, until = explanations._compare_window(cause, at, start, end)
    from tracer.services.why import compare

    peers = compare.prompt_peers(project, str(cause["ref"]))
    read = None
    if peers is not None:
        followers = explanations._followers(explanation, cause, [], peers)
        after = explanations._held_over(explanation, cause, followers)
        read = topic_compare.compare_change(
            project, metric, since, until, cause, peers, after, followers
        )
    comparisons = dict(result.get("comparisons") or {})
    if read is not None and read["days"]:
        comparisons[cause_id] = read
    before, after = explanations.split_windows(change, onset, start, end, "day")
    split = topic_compare.auto_split(
        project, metric, before, after, topic_compare.OWN_KEYS["prompt"]
    )
    if split["split"] is not None:
        result["decompose"] = split
    name = f"{metric.get('name', '')} · {metric.get('measure_label', '')}"
    answer = explain.explain(
        change,
        result.get("lanes") or [],
        events,
        comparisons,
        bucket="day",
        metric=explanations.metric_phrase(metric, name, "day"),
        unit="%",
    )
    result.update(comparisons=comparisons, compare_reason=None, **answer)
    explanation.result = explanations.plain(result)
    WhyExplanation._base_manager.filter(pk=explanation.pk).update(
        result=explanation.result
    )
    return explanation


def relane_saved(project: Project) -> list[str]:
    """Reads the lanes of the seeded snapshots again once the spans are
    written, with the explainer's own re-read (``explanations.relane``): the
    snapshots were built before ClickHouse had the spans, so the model, tool
    and other span lanes read as not connected until then. A line for each
    snapshot; one whose re-read fails keeps what it said."""
    from tracer.services.why import explanations

    lines = []
    for name, pk in (
        ("release", explanation_id(project.id)),
        ("steady", steady_explanation_id(project.id)),
    ):
        try:
            changed = explanations.relane(str(pk))
        except Exception as exc:  # noqa: BLE001 - the snapshot stands without it
            lines.append(f"Why lanes ({name}): not read again ({type(exc).__name__}).")
            continue
        said = "changed" if changed else "unchanged"
        lines.append(f"Why lanes ({name}): read again ({said}).")
    return lines


def topic_points(seed: ProjectSeed, key: str) -> list[dict]:
    """One topic's daily resolution rate over the seeded days, as the
    explainer's series reads it: ``[{t, n, value}]``, days with units only."""
    points = []
    for k, (n, resolved) in enumerate(seed.topic_days.get(key) or []):
        if n:
            points.append(
                {
                    "t": seed.timeline.day_start(k),
                    "n": n,
                    "value": 100.0 * resolved / n,
                }
            )
    return points


def seed_steady_explanation(
    seed: ProjectSeed, release: WhyExplanation
) -> WhyExplanation | None:
    """A saved explanation of a topic whose resolution rate held, so What
    changed has normal ups and downs to show beside the release's drop. The
    topic is the largest one the release did not move whose daily rate the
    explainer's own change-point test reads as normal ups and downs; its
    last day is read against the range of the days before it. The changes
    it lists are the release explanation's own. None when no topic held."""
    from tracer.services.why import change_points, explain, explanations, topic_series

    spec, project, timeline = seed.spec, seed.project, seed.timeline
    size = {key: sum(n for n, _ in days) for key, days in seed.topic_days.items()}
    picked: tuple[TopicSpec, list[dict], dict] | None = None
    for topic in sorted(spec.want, key=lambda t: (-size.get(t.key, 0), t.key)):
        if topic.prev_rates is not None:
            continue
        if spec.release is not None and topic.key == spec.release.topic:
            continue
        points = topic_points(seed, topic.key)
        if len(points) < 2 * change_points.MIN_SEGMENT:
            continue
        change = change_points.detect(points)
        if change["is_noise"]:
            picked = (topic, points, change)
            break
    if picked is None:
        return None
    topic, points, change = picked
    saved = release.result or {}
    events = explanations._events_back(saved.get("events") or [])
    sources = saved.get("lanes") or []
    answer = explain.explain(
        change,
        sources,
        events,
        {},
        bucket="day",
        metric=f"{topic.name.lower()} resolution rate",
        latest=points[-1]["value"],
        unit="%",
    )
    result = {
        "series": {"points": points, "unit": "%"},
        "change": change,
        "events": events,
        "lanes": sources,
        "comparisons": {},
        **answer,
    }
    asked = {
        "type": topic_series.TYPE,
        "id": MEASURE,
        "topic_id": str(seed.topic_ids[("want", topic.key)]),
        "lens": "want",
    }
    fallback = {
        **asked,
        "name": topic.name,
        "unit": spec.unit,
        "higher_is_better": True,
        "measure_label": "Resolution rate",
    }
    metric = topic_series.resolve(project, asked) or fallback
    start, end = timeline.day_start(0), timeline.window_end()
    label = f"{topic.name} · Resolution rate"
    request = explanations.request_for(metric, label, start, end, "day")
    return WhyExplanation.no_workspace_objects.create(
        id=steady_explanation_id(project.id),
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        created_by=seed.user,
        status="completed",
        stage="done",
        progress={"step": len(explanations.STAGES), "steps": len(explanations.STAGES)},
        request=request,
        result=explanations.plain(result),
        snapshot_at=timeline.end,
        truth_status="still_true",
        truth_checked_at=timeline.end,
    )


def _cycle(lines: tuple[str, ...], i: int) -> str:
    return lines[i % len(lines)]


def _after_break(
    entry: dict,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, str] | None]:
    """(customer lines, agent lines, last turn or None) for the turns after
    the one where a unit broke. A user who left has no last turn."""
    reply: str = entry["reply"]
    customers, agents, ending = CHAT_AFTER[entry["bucket"]]
    if entry["bucket"] == "unresolved":
        agents = (reply, CHAT_RECHECK)
    else:
        agents = tuple(line for line in agents if line != reply) or agents
    pushback: str = entry.get("pushback") or ""
    if pushback:
        customers = (pushback, *customers)
    return customers, agents, None if entry["outcome"] == "abandoned" else ending


def _conversation(entry: dict) -> list[tuple[str, str]]:
    """The unit's turns as ``(customer line, agent line)``, as many as its
    metrics count. A failed unit has its own reply on its ``broke_turn``; a
    resolved one has the topic's answer on the turn before the last, then
    the customer's thanks. The report's text and the seeded spans both read
    these turns."""
    turns = max(1, int(entry["metrics"]["turns"] or 1))
    customers: tuple[str, ...] = ()
    agents: tuple[str, ...] = ()
    ending: tuple[str, str] | None = CHAT_THANKS
    if entry["failed"] and entry["reply"] and entry.get("broke_turn"):
        key = min(int(entry["broke_turn"]), turns)
        said: str = entry["reply"]
        customers, agents, ending = _after_break(entry)
    else:
        key = max(1, turns - 1)
        said = entry.get("answer") or CHAT_ANSWER
    pairs: list[tuple[str, str]] = []
    for n in range(1, key + 1):
        customer = entry["ask"] if n == 1 else _cycle(CHAT_WAIT_CUSTOMER, n - 2)
        if n == key:
            agent = said
        elif n == 1:
            agent = CHAT_OPEN
        else:
            agent = _cycle(CHAT_WAIT_AGENT, n - 2)
        pairs.append((customer, agent))
    rest = turns - key
    if ending is not None and rest:
        rest -= 1
    pairs.extend((_cycle(customers, i), _cycle(agents, i)) for i in range(rest))
    if ending is not None and len(pairs) < turns:
        pairs.append(ending)
    return pairs


def _transcript(entry: dict) -> str:
    """The unit's conversation as ``[Turn N] Customer: ...`` and ``Agent:
    ...`` lines (``_conversation``)."""
    return "\n\n".join(
        f"[Turn {n}] Customer: {customer}\nAgent: {agent}"
        for n, (customer, agent) in enumerate(_conversation(entry), start=1)
    )


def _report_unit(entry: dict) -> dict:
    keys = {item["key"] for item in REPORT_ATTRIBUTES}
    metrics = entry["metrics"]
    return {
        "unit_id": entry["unit_id"],
        "session_id": entry["unit_id"],
        "user_id": entry["user_id"],
        "label": entry["topic_name"],
        "time": entry["time"],
        "excerpt": entry["ask"],
        "summary": entry["summary"],
        "content": _transcript(entry),
        "lens_answer": entry["topic_name"],
        "topic": entry["topic_name"],
        "category_id": entry["topic"],
        "sub_category_id": (
            f"{entry['topic']}-{entry['sub'] + 1}" if entry["sub"] is not None else ""
        ),
        "facets": {
            "outcome": entry["outcome"],
            "failure_present": entry["failed"],
            "sentiment": entry["sentiment"],
            "broke_at_turn": entry["broke_turn"] if entry["failed"] else None,
            "attributes": {
                key: value for key, value in entry["attrs"].items() if key in keys
            },
        },
        "metrics": {
            "turns": metrics["turns"],
            "errors": metrics["error_count"],
            "latency_ms": metrics["latency_ms"],
            "cost": metrics["cost_usd"],
        },
    }


def _resolved(entries) -> float | None:
    if not entries:
        return None
    return sum(1 for entry in entries if entry["bucket"] == "resolved") / len(entries)


def _unresolved(entries) -> int:
    """How many of ``entries`` did not end resolved."""
    return sum(1 for entry in entries if entry["bucket"] != "resolved")


def number_first(n: int, total: int, what: str) -> str:
    """A report headline as the report writes one (``summary.HEADLINE_RULE``):
    ``"<n> of <N> (<p>%) · <what happened>"``."""
    share = round(100 * n / total) if total else 0
    return f"{n:,} of {total:,} ({share}%) · {what}"


def _conversations(count: int, word: str = "") -> str:
    """``"68 conversations"``, ``"1 sampled conversation"``."""
    noun = "conversation" if count == 1 else "conversations"
    return " ".join(part for part in (f"{count:,}", word, noun) if part)


def _report_summary(seed: ProjectSeed) -> dict:
    """Findings, highlights and examples, with numbers read from the report's
    own units and citations to units it holds."""
    release = seed.spec.release
    refs: dict[str, int] = {}
    cited: list[tuple[int, dict]] = []
    for name, *_ in REPORT_PICKS:
        for entry in seed.picks.get(name, []):
            if entry["unit_id"] not in refs:
                refs[entry["unit_id"]] = len(refs) + 1
                cited.append((refs[entry["unit_id"]], entry))

    def ref_list(name):
        return [
            {"ref": refs[entry["unit_id"]], "unit_id": entry["unit_id"]}
            for entry in seed.picks.get(name, [])
        ]

    def tags(name):
        return " ".join(f"#{item['ref']}" for item in ref_list(name))

    def evidence(name):
        return [
            {"unit_id": entry["unit_id"], "quote": entry["reply"]}
            for entry in seed.picks.get(name, [])
            if entry["reply"]
        ]

    by_topic: dict[str, list[dict]] = {}
    for entry in seed.sample:
        by_topic.setdefault(entry["topic"], []).append(entry)
    # Each headline leads with its number, as the report writes one: "<n> of
    # <N> (<p>%) · <what happened>", n and N counted in the report's sample.
    # The detail says they are the sample's: they can differ from the live
    # Topics figures, which count every unit.
    findings = []
    refund = by_topic.get(release.topic, [])
    if refund:
        new = [entry for entry in refund if entry["on_release"]]
        before = [entry for entry in refund if not entry["on_release"]]
        # "not resolved" counts every outcome short of resolved, as the
        # table's Failure % does and as the Why story's resolution rate
        # reads it. "unresolved" is the table's narrower Unresolved %
        # (unresolved and abandoned), which finding 2 uses.
        headline = number_first(_unresolved(refund), len(refund), "not resolved")
        if new and before:
            headline += (
                f": {release.version} {_pct(_unresolved(new) / len(new))} vs "
                f"{release.previous_version} "
                f"{_pct(_unresolved(before) / len(before))}"
            )
        findings.append(
            {
                "headline": headline,
                "detail": (
                    f"Refund status, {_conversations(len(refund), 'sampled')}. "
                    f"On {release.name} the agent says a refund is done while the "
                    f"refund tool still reports it as pending {tags('refund')}"
                ).strip(),
                "action": (
                    'Only confirm a refund after the refund tool returns "issued". '
                    'For "pending", say when it will settle.'
                ),
                "severity": "high",
                "category_ids": [release.topic],
                "refs": ref_list("refund"),
                "evidence": evidence("refund"),
            }
        )
    cancel = by_topic.get("cancel-sub", [])
    if cancel:
        ended = sum(entry["bucket"] == "unresolved" for entry in cancel)
        findings.append(
            {
                "headline": number_first(
                    ended, len(cancel), "cancellations unresolved, new this week"
                ),
                "detail": (
                    f"Cancel subscription, {_conversations(len(cancel), 'sampled')}"
                    ". There is no cancel action in chat, so the agent repeats a "
                    f"discount offer {tags('cancel')}"
                ).strip(),
                "action": (
                    'Add a cancel action, or hand over to a person after the first "no '
                    'thanks".'
                ),
                "severity": "medium",
                "category_ids": ["cancel-sub"],
                "refs": ref_list("cancel"),
                "evidence": evidence("cancel"),
            }
        )
    address = by_topic.get("change-address", [])
    if address:
        findings.append(
            {
                "headline": number_first(
                    _unresolved(address), len(address), "address changes not done"
                ),
                "detail": (
                    f"Change delivery address, "
                    f"{_conversations(len(address), 'sampled')}. The agent cannot "
                    "edit an order once it is placed, and does not say what to do "
                    f"instead {tags('address')}"
                ).strip(),
                "action": (
                    "Add an address-change tool for unshipped orders and a carrier "
                    "redirect link for shipped ones."
                ),
                "severity": "medium",
                "category_ids": ["change-address"],
                "refs": ref_list("address"),
                "evidence": evidence("address"),
            }
        )
    # Each highlight's full title, its card title of six words at most (as
    # the design writes one, "Offer repeated, cancel ignored") and why it
    # was picked.
    titles = {
        "refund": (
            "Told the refund was done while it was still pending",
            "Refund claimed, still pending",
            f"Shows the failure that started with {release.name}.",
        ),
        "cancel": (
            "Asked to cancel and got the discount offer again",
            "Offer repeated, cancel ignored",
            "Shows why cancellations end unresolved.",
        ),
        "address": (
            "Could not change the address on a placed order",
            "Address change refused, no tool",
            "The agent has no tool for this request.",
        ),
        "track": (
            "Found the order and gave a delivery time",
            "Order found, delivery time given",
            "A typical resolved conversation.",
        ),
    }
    pick_of = {
        entry["unit_id"]: name for name in seed.picks for entry in seed.picks[name]
    }
    highlights = []
    examples = []
    for ref, entry in cited:
        title, short_title, reason = titles[pick_of[entry["unit_id"]]]
        highlights.append(
            {
                "ref": ref,
                "unit_id": entry["unit_id"],
                "category_id": entry["topic"],
                "title": title,
                "short_title": short_title,
                "summary": entry["summary"],
                "reason": reason,
                "quote": entry["reply"] or entry["ask"],
            }
        )
        examples.append(
            {"ref": ref, "unit_id": entry["unit_id"], "category_id": entry["topic"]}
        )
    return {
        "title": REPORT_QUESTION,
        "findings": findings,
        "highlights": highlights,
        "examples": examples,
        "verification": {"quotes": True},
    }


def seed_report(seed: ProjectSeed) -> InsightRun:
    """One usage report over a sample of this week's units: categories are
    the topics, subcategories their subtopics."""
    from ee.agenthub.insights.stats import measure

    spec, project, timeline = seed.spec, seed.project, seed.timeline
    tops: list[dict] = []
    subs: list[dict] = []
    for topic in spec.want:
        children = [f"{topic.key}-{j + 1}" for j in range(len(topic.subtopics))]
        tops.append(
            {
                "id": topic.key,
                "name": topic.name,
                "description": topic.description,
                "status": "active",
                "level": 1,
                "parent_id": None,
                "children": children,
                "has_children": bool(children),
            }
        )
        subs.extend(
            {
                "id": child,
                "name": name,
                "description": "",
                "status": "active",
                "level": 2,
                "parent_id": topic.key,
                "children": [],
                "has_children": False,
            }
            for child, name in zip(children, topic.subtopics, strict=True)
        )
    units = [_report_unit(entry) for entry in seed.sample]
    rows = [
        {**unit, "key": unit["unit_id"], "time": unit["time"].isoformat()}
        for unit in units
    ]
    result = measure(rows, tops, subs, REPORT_ATTRIBUTES)
    week_start = timeline.day_start(WEEK)
    scope = {
        "preset": "Custom",
        "filters": [],
        "window": [week_start.isoformat(), timeline.end.isoformat()],
    }
    taxonomy = {"tops": tops, "subs": subs}
    result.update(
        {
            "taxonomy": taxonomy,
            "sample_size": len(units),
            "population_size": seed.week_total,
            "excluded": 0,
            "failed": 0,
            "skipped": 0,
            "engine": {"kind": "synthetic"},
            "summary": _report_summary(seed),
        }
    )
    config = InsightConfig.no_workspace_objects.create(
        id=report_config_id(project.id),
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        created_by=seed.user,
        name=REPORT_QUESTION,
        unit="sessions",
        lens="usage",
        question=REPORT_QUESTION,
        sample_size=REPORT_SAMPLE,
        attributes=REPORT_ATTRIBUTES,
        taxonomy=taxonomy,
        scope=scope,
    )
    run = InsightRun.no_workspace_objects.create(
        id=report_run_id(project.id),
        config=config,
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        created_by=seed.user,
        status="completed",
        stage="done",
        unit="sessions",
        scope=scope,
        settings={
            "lens": "usage",
            "name": REPORT_QUESTION,
            "question": REPORT_QUESTION,
            "attributes": REPORT_ATTRIBUTES,
            "sampling": "random",
        },
        population_size=seed.week_total,
        sample_size=len(units),
        analysed_count=len(units),
        taxonomy_mode="discover",
        result=result,
        started_at=timeline.end - timedelta(minutes=2),
        finished_at=timeline.end,
        source_created_at=week_start,
    )
    InsightUnit.objects.bulk_create(
        [InsightUnit(run=run, status="done", included=True, **unit) for unit in units],
        batch_size=500,
    )
    return run


def seed_compare(seed: ProjectSeed, run: InsightRun, prompt: dict) -> InsightRun:
    """The usage report's units in the release's topic compared by the
    prompt version each ran: the release's against the earlier versions, as
    a change explanation's Report starts one on the topic that moved, saved
    complete (``_insights_demo_compare``). It reads that topic's sessions,
    not the whole project's, so its findings are the release's story."""
    from tracer.management.commands import _insights_demo_compare as compare

    release = seed.spec.release
    return compare.seed_compare_report(
        run,
        question=(
            f"What do {release.name} sessions do differently from earlier versions?"
        ),
        groups={"a": release.name, "b": "Earlier versions"},
        group_of=compare.in_category(
            compare.by_attribute("prompt_version", release.version), release.topic
        ),
        split={"lane": "prompt", "value": str(prompt[release.version])},
        population_size=sum(seed.volumes[release.topic][WEEK:]),
    )


# ── Scope, projects and reset ───────────────────────────────────────────────
def resolve_scope(options) -> tuple:
    """(organization, workspace, user) from --org-id and --workspace-id, or
    from --email: the user's organization and, without --workspace-id, its
    default workspace. The email is never echoed."""
    email = (options.get("email") or "").strip()
    org_id = options.get("org_id")
    workspace_id = options.get("workspace_id")
    if not email and not (org_id and workspace_id):
        raise CommandError("Pass --org-id and --workspace-id, or --email.")
    user = None
    if email:
        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            raise CommandError("No user has that email.")
    try:
        if org_id:
            organization = Organization.objects.filter(pk=org_id).first()
        else:
            organization = getattr(user, "organization", None)
        if organization is None:
            raise CommandError("Organization not found.")
        workspaces = Workspace.no_workspace_objects.filter(organization=organization)
        if workspace_id:
            workspace = workspaces.filter(pk=workspace_id).first()
        else:
            workspace = workspaces.filter(is_default=True).first()
    except (ValueError, ValidationError) as exc:
        raise CommandError("Check the organization and workspace ids.") from exc
    if workspace is None:
        raise CommandError("Workspace not found in that organization.")
    return organization, workspace, user


def generation_of(project: Project) -> int:
    """Which copy of its seeded project this is (``GENERATION_KEY``)."""
    value = (project.metadata or {}).get(GENERATION_KEY)
    return value if type(value) is int else 0


def newest_copy(spec: ProjectSpec, organization, workspace) -> Project | None:
    """The newest copy of a seeded project, retired or not; None before the
    first run. A copy carries the seed's mark and the id its generation
    gives, so a project the seed did not create is never one. Its generation
    is read from the copy, so an earlier one missing changes nothing."""
    marked = Project._base_manager.filter(
        organization=organization, metadata__seeded_by=SEED_MARK
    )
    copies = [
        project
        for project in marked
        if project.pk
        == project_id(organization.id, workspace.id, spec.key, generation_of(project))
    ]
    return max(copies, key=generation_of, default=None)


def ensure_project(spec: ProjectSpec, organization, workspace, user) -> Project:
    """The seeded project's newest copy, or the first one, created with a
    fixed id. A project of the same name that the seed did not create is
    never adopted."""
    found = newest_copy(spec, organization, workspace)
    pk = found.pk if found else project_id(organization.id, workspace.id, spec.key)
    clash = (
        Project._base_manager.filter(
            organization=organization,
            workspace=workspace,
            name=spec.name,
            trace_type="observe",
            deleted=False,
        )
        .exclude(pk=pk)
        .exists()
    )
    if clash:
        raise CommandError(NAME_TAKEN.format(name=spec.name))
    if found is not None:
        if found.deleted:
            Project._base_manager.filter(pk=pk).update(deleted=False, deleted_at=None)
            found.deleted = False
        return found
    return _create_project(spec, organization, workspace, user, 0)


def _create_project(
    spec: ProjectSpec, organization, workspace, user, generation: int
) -> Project:
    pk = project_id(organization.id, workspace.id, spec.key, generation)
    if Project._base_manager.filter(pk=pk).exists():
        # The id is taken by a project that lost the seed's mark.
        raise CommandError(NAME_TAKEN.format(name=spec.name))
    metadata: dict = {"seeded_by": SEED_MARK}
    if generation:
        metadata[GENERATION_KEY] = generation
    project = Project(
        id=pk,
        name=spec.name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        source=spec.source,
        metadata=metadata,
        user=user,
    )
    project.save()
    return project


def replace_project(spec: ProjectSpec, project: Project, workspace, user) -> Project:
    """Retires a seeded project as the app's own project delete does (a soft
    delete, so its name is free and no view lists it) and creates its next
    copy. The retired copy's ClickHouse rows stay where they are."""
    from tracer.services.project_deletion import soft_delete_projects

    soft_delete_projects(
        Project.no_workspace_objects.filter(pk=project.pk), project.trace_type
    )
    return _create_project(
        spec, project.organization, workspace, user, generation_of(project) + 1
    )


def seeded_ask_ids(projects: list[Project], part: str) -> list[uuid.UUID]:
    """The ids of every seeded Ask run's ``part`` (template, config, task or
    run): support-agent's two, then the rest on their own projects."""
    by_key = {
        spec.key: project for spec, project in zip(PROJECTS, projects, strict=True)
    }
    ids = [ask_id(projects[0].id, key, part) for key in ASK_KEYS]
    ids += [
        ask_id(by_key[spec_key].id, key, part)
        for spec_key, key in (*MORE_ASK_KEYS, *LIVE_ASK_KEYS)
        if spec_key in by_key
    ]
    return ids


def by_spec_key(projects: list[Project]) -> dict[str, Project]:
    """The seeded projects by their spec's key."""
    return dict(zip((spec.key for spec in PROJECTS), projects, strict=True))


def _seeded_extras(projects: list[Project]) -> dict:
    """The seed's rows outside the Topics tables, by model."""
    support = projects[0]
    template = prompt_template_id(support.id)
    markers = [
        marker_id(project.id, spec.release.name)
        for spec, project in zip(PROJECTS, projects, strict=True)
        if spec.release is not None
    ]
    # The scenarios' evals (``_insights_demo_scenarios``): each config and its
    # template, whose versions go with it.
    keyed = by_spec_key(projects)
    evals = scenarios.eval_ids(keyed)
    # The Ask runs' task goes first: it takes its run, rows and answers with
    # it, then the question's config and its template (and versions).
    from model_hub.models.develop_annotations import AnnotationsLabels
    from tracer.management.commands import _insights_demo_annotations as notes
    from tracer.management.commands import _insights_demo_compare as compare
    from tracer.management.commands import _insights_demo_rescore as rescores
    from tracer.models.monitor import UserAlertMonitor

    # The eval story's explanation, its expected mark and its monitor, and
    # its re-score's task and pinned copies.
    eval_story = scenarios.eval_story_rows(keyed)
    rescored = rescores.rescore_rows(keyed)
    changes = [*markers, *scenarios.marked_ids(keyed)]
    changes += eval_story.get(ChangeMarker, [])
    return {
        # The annotation labels go first: their scores go with them.
        AnnotationsLabels: notes.label_ids(keyed),
        ChangeMarker: changes,
        WhyExplanation: [
            explanation_id(support.id),
            steady_explanation_id(support.id),
            *scenarios.story_ids(keyed),
            *eval_story.get(WhyExplanation, []),
        ],
        UserAlertMonitor: eval_story.get(UserAlertMonitor, []),
        # The usage report, and the report comparing its units by version.
        InsightConfig: [
            report_config_id(support.id),
            compare.compare_config_id(report_run_id(support.id)),
        ],
        PromptTemplate: [template],
        EvalTask: seeded_ask_ids(projects, "task") + rescored.get(EvalTask, []),
        CustomEvalConfig: [
            *seeded_ask_ids(projects, "config"),
            *evals[CustomEvalConfig],
            *rescored.get(CustomEvalConfig, []),
        ],
        EvalTemplate: seeded_ask_ids(projects, "template") + evals[EvalTemplate],
    }


def already_seeded(projects: list[Project]) -> bool:
    ids = [project.id for project in projects]
    if TopicConfig._base_manager.filter(project_id__in=ids).exists():
        return True
    if TopicSessionFact._base_manager.filter(project_id__in=ids).exists():
        return True
    return any(
        model._base_manager.filter(pk__in=pks).exists()
        for model, pks in _seeded_extras(projects).items()
    )


def _delete_project_rows(model, project_pk, batch: int) -> int:
    """Deletes every row of ``model`` (a Topics table keyed by project) of
    one seeded project through the ORM. A model no row points at goes in one
    statement, as Django deletes a model with nothing to cascade to without
    reading its rows; one that rows point at is read to cascade, so it goes
    ``batch`` rows at a time, reading only their ids."""
    rows = model._base_manager.filter(project_id=project_pk)
    if not model._meta.related_objects:
        deleted: int = rows.delete()[0]
        return deleted
    removed = 0
    while True:
        ids = list(rows.order_by().values_list("pk", flat=True)[:batch])
        if not ids:
            return removed
        chunk = model._base_manager.filter(pk__in=ids).only("pk")
        removed += chunk.delete()[0]


def reset(projects: list[Project], batch: int) -> int:
    """Deletes what an earlier run wrote: every Topics row of the seeded
    projects and the seed's own markers, explanation, report, prompt and Ask
    runs. Returns how many rows went. No ClickHouse row is removed here or
    later: see ``replace_project`` and ``_insights_demo_spans``."""
    removed = 0
    # An Ask run's answers name their task by id only (no foreign key in the
    # database), so they go by that id first. Their Error Feed memberships are
    # retired through the service; the rows then go, because a reseed writes
    # the same ids again. The eval story's re-score runs as an Ask run does:
    # its results and rows go the same way.
    from tracer.management.commands import _insights_demo_rescore as rescores
    from tracer.services.eval_tasks.entries import soft_delete_eval_results

    keyed = by_spec_key(projects)
    tasks = seeded_ask_ids(projects, "task") + rescores.task_ids(keyed)
    answers = EvalLogger._base_manager.filter(
        eval_task_id__in=[str(task) for task in tasks]
    )
    soft_delete_eval_results(answers)
    removed += answers.delete()[0]
    removed += InstantEvalAnswer.objects.filter(task_id__in=tasks).delete()[0]
    removed += InstantEvalRow.objects.filter(task_id__in=tasks).delete()[0]
    # The scenarios' eval results go the same way, before their configs.
    evals = scenarios.eval_ids(keyed)
    results = EvalLogger._base_manager.filter(
        custom_eval_config_id__in=list(evals[CustomEvalConfig])
    )
    soft_delete_eval_results(results)
    removed += results.delete()[0]
    for project in projects:
        pid = project.id
        # The map's points and the assignments are the only rows that point
        # at a fact, and nothing points at them: of the three tables,
        # hundreds of thousands of rows at full size, those two go in one
        # statement each, first, and the facts, which Django's cascade reads
        # before it deletes them, ``batch`` at a time by id.
        removed += _delete_project_rows(TopicMapPoint, pid, batch)
        removed += TopicMapLayout._base_manager.filter(project_id=pid).delete()[0]
        removed += _delete_project_rows(TopicAssignment, pid, batch)
        removed += _delete_project_rows(TopicSessionFact, pid, batch)
        removed += TopicCentroid._base_manager.filter(project_id=pid).delete()[0]
        removed += TopicReviewItem._base_manager.filter(project_id=pid).delete()[0]
        removed += Topic._base_manager.filter(project_id=pid).delete()[0]
        removed += TopicTaxonomyVersion._base_manager.filter(project_id=pid).delete()[0]
        removed += TopicConfig._base_manager.filter(project_id=pid).delete()[0]
    for model, pks in _seeded_extras(projects).items():
        removed += model._base_manager.filter(pk__in=pks).delete()[0]
    return removed


def lay_out_maps(seeds) -> list[str]:
    """Writes the map's layout of every grouping of each project that got
    map vectors, so the conversation map draws at once. One line per
    project."""
    lines: list[str] = []
    for seed in seeds:
        if not seed.counts["map_units"]:
            continue
        parts: list[str] = []
        with transaction.atomic():
            for lens in MAP_LENSES:
                dots, recent = write_map_layout(seed, lens)
                if dots:
                    parts.append(f"{lens} {dots:,} units ({recent:,} recent)")
            TopicConfig.no_workspace_objects.filter(project=seed.project).update(
                last_layout_at=seed.timeline.end - RECENT_WINDOW
            )
        lines.append(f"Map of {seed.spec.name}: {', '.join(parts)}.")
    return lines


def feel_lobes(rows: list[dict]) -> set[tuple[str, str]]:
    """Each feeling's ``MAP_FEEL_LOBES`` biggest requests, as ``(feeling,
    want group)``: the lobes the feelings map draws. Other and suggestions
    are no request of their own."""
    counts = Counter(
        (row["groups"]["feel"], row["groups"]["want"])
        for row in rows
        if row["groups"]["want"] != "other"
        and not row["groups"]["want"].startswith("sug:")
    )
    by_feeling: dict[str, list[tuple[int, str]]] = {}
    for (feeling, want), n in counts.items():
        by_feeling.setdefault(feeling, []).append((n, want))
    lobes: set[tuple[str, str]] = set()
    for feeling, wants in by_feeling.items():
        wants.sort(key=lambda item: (-item[0], item[1]))
        lobes.update((feeling, want) for _, want in wants[:MAP_FEEL_LOBES])
    return lobes


def recent_map_rows(seed, rows: list[dict]) -> list[dict]:
    """The units the 10-minute placer would have placed since the nightly
    layout: the newest read, in the last ``RECENT_WINDOW``, at most
    ``RECENT_SHARE`` of the grouping."""
    since = seed.timeline.end - RECENT_WINDOW
    newest = sorted(rows, key=lambda row: row["read_at"], reverse=True)
    newest = newest[: int(len(rows) * RECENT_SHARE)]
    return [row for row in newest if row["read_at"] >= since]


def write_map_layout(seed, lens: str) -> tuple[int, int]:
    """Writes one grouping's layout as the nightly run leaves it: every unit
    with the grouping's vector at its place in the design (``map_point``),
    the layout dated just before the newest units, and those drawn hollow,
    as the 10-minute placer leaves them. The layout job is the product's
    way to lay a map out; for the demo the design's arrangement is written
    directly, so the groups stay apart in the top-down view. Returns (units,
    hollow units)."""
    rows = [row for row in seed.map_rows if lens in row["groups"]]
    if not rows:
        return 0, 0
    sizes = Counter(row["groups"][lens] for row in rows)
    largest = max(sizes.values())
    lobes = feel_lobes(rows) if lens == "feel" else set()
    recent = recent_map_rows(seed, rows)
    hollow = {row["index"] for row in recent}
    computed_at = seed.timeline.end - RECENT_WINDOW
    if recent:
        computed_at = min(row["read_at"] for row in recent) - timedelta(seconds=1)
    key = f"{seed.project.id}:{lens}:{seed.timeline.end.isoformat()}"
    version = f"seed-{hashlib.sha256(key.encode()).hexdigest()[:16]}"
    points = []
    for row in rows:
        spread = map_spread(sizes[row["groups"][lens]], largest)
        lobe = (row["groups"][lens], row["groups"]["want"]) in lobes
        x, y, z = map_point(seed.spec.key, lens, row, spread, lobe=lobe)
        points.append(
            TopicMapPoint(
                id=seed_id(seed.project.id, "map-point", lens, row["index"]),
                project_id=seed.project.id,
                lens=lens,
                fact_id=row["fact"],
                unit_id=row["unit"],
                x=x,
                y=y,
                z=z,
                placed=row["index"] in hollow,
                layout_version=version,
            )
        )
    TopicMapLayout.no_workspace_objects.create(
        id=seed_id(seed.project.id, "map-layout", lens),
        project=seed.project,
        lens=lens,
        layout_version=version,
        scheme=MAP_SCHEME,
        computed_at=computed_at,
        point_count=len(points),
        sessions_per_point=0,
        bounds={
            "min": [min(getattr(p, axis) for p in points) for axis in "xyz"],
            "max": [max(getattr(p, axis) for p in points) for axis in "xyz"],
        },
    )
    TopicMapPoint.no_workspace_objects.bulk_create(points, batch_size=seed.batch)
    return len(points), len(hollow)


def _end(value) -> datetime:
    if value in (None, ""):
        return timezone.now()
    if isinstance(value, datetime):
        end = value
    else:
        parsed = parse_datetime(str(value))
        if parsed is None:
            raise CommandError("--end must be an ISO date and time.")
        end = parsed
    if end.tzinfo is None:
        end = end.replace(tzinfo=UTC)
    return end


class Command(BaseCommand):
    help = (
        "Seed a live Topics demo (support-agent, coding-agent and "
        "voice-concierge) into one organization and workspace. Writes "
        "customer-visible data: run it only where that is approved. The "
        "ClickHouse rows of earlier runs are never removed: each --reset of a "
        "full run leaves them there under a retired project, where they keep "
        "costing storage and trace_dict memory."
    )

    def add_arguments(self, parser):
        parser.add_argument("--org-id", dest="org_id")
        parser.add_argument("--workspace-id", dest="workspace_id")
        parser.add_argument(
            "--email",
            help="Find the organization (and its default workspace) of this user.",
        )
        parser.add_argument(
            "--scale",
            type=float,
            default=1.0,
            help="Share of the full volume to write (default 1.0).",
        )
        parser.add_argument(
            "--reset",
            action="store_true",
            help=(
                "Replace what an earlier run wrote. Its Topics rows are deleted "
                "and written again. A project whose every unit was written to "
                "ClickHouse is retired (soft-deleted, with anything saved in it) "
                "and seeded again under a new id, so links to it change. Its "
                "ClickHouse rows stay for good and keep costing storage and "
                "trace_dict memory: about 1.3 KB a trace, so some 2 GB for each "
                "reset at full scale."
            ),
        )
        parser.add_argument(
            "--end",
            help="The last moment of the data, ISO (default now).",
        )
        parser.add_argument(
            "--batch-size",
            dest="batch_size",
            type=int,
            default=DEFAULT_BATCH,
        )
        parser.add_argument(
            "--span-units",
            dest="span_units",
            type=int,
            default=None,
            help=(
                "Instead of every unit, write only this many support-agent "
                "sessions to ClickHouse, the newest of each topic this week; "
                "coding-agent gets a quarter as many traces. The units the "
                "root causes, the report and each topic's example cards show "
                "come on top. 0 writes none (at most "
                f"{MAX_SPAN_UNITS:,}). Observe, the filters and Ask then read "
                "fewer units than Topics counts."
            ),
        )
        parser.add_argument(
            "--every-unit",
            dest="every_unit",
            action="store_true",
            help=(
                "Write every unit Topics counts to ClickHouse (each "
                "support-agent session and coding-agent trace of both weeks), "
                "so every view reads the same population. The default unless "
                "--span-units is given. About ten spans a session."
            ),
        )
        parser.add_argument(
            "--map-units",
            dest="map_units",
            type=int,
            default=DEFAULT_MAP_UNITS,
            help=(
                "Units of each project given map vectors in every grouping, "
                "then laid out by the map's own job so the conversation map "
                f"draws at once. 0 writes none (default {DEFAULT_MAP_UNITS:,}, "
                f"at most {MAX_MAP_UNITS:,})."
            ),
        )

    def handle(self, *args, **options):
        # Imported here: the spans module reads this one's specs.
        from tracer.management.commands import _insights_demo_spans as demo_spans

        scale = options.get("scale")
        scale = 1.0 if scale is None else float(scale)
        if not 0 < scale <= MAX_SCALE:
            raise CommandError(f"--scale must be above 0 and at most {MAX_SCALE:g}.")
        batch = int(options.get("batch_size") or DEFAULT_BATCH)
        if batch < MIN_BATCH:
            raise CommandError(f"--batch-size must be at least {MIN_BATCH}.")
        # Every unit's ClickHouse rows, kept with the Topics rows and written
        # after the commit (``_insights_demo_spans.Every``), unless a number
        # of the newest units is asked for instead: then Topics counts more
        # units than Observe, the filters and Ask read.
        given = options.get("span_units")
        every = bool(options.get("every_unit")) or given is None
        span_units = DEFAULT_SPAN_UNITS if given is None else int(given)
        if not 0 <= span_units <= MAX_SPAN_UNITS:
            raise CommandError(
                f"--span-units must be from 0 to {MAX_SPAN_UNITS:,} (0 writes none)."
            )
        map_units = options.get("map_units")
        map_units = DEFAULT_MAP_UNITS if map_units is None else int(map_units)
        if not 0 <= map_units <= MAX_MAP_UNITS:
            raise CommandError(
                f"--map-units must be from 0 to {MAX_MAP_UNITS:,} (0 writes none)."
            )
        organization, workspace, user = resolve_scope(options)
        try:
            timeline = Timeline(_end(options.get("end")))
        except ValueError as exc:
            raise CommandError(f"--end: {exc}") from exc

        writers: list = []
        replaced: list[tuple[Project, Project]] = []
        with transaction.atomic():
            projects = [
                ensure_project(spec, organization, workspace, user) for spec in PROJECTS
            ]
            removed = None
            if options.get("reset"):
                removed = reset(projects, batch)
            elif already_seeded(projects):
                raise CommandError(ALREADY_SEEDED)
            for i, (spec, project) in enumerate(zip(PROJECTS, projects, strict=True)):
                if demo_spans.spent(project, every):
                    projects[i] = replace_project(spec, project, workspace, user)
                    replaced.append((project, projects[i]))
            seeds = []
            for spec, project in zip(PROJECTS, projects, strict=True):
                seed = ProjectSeed(
                    spec, project, timeline, scale=scale, batch=batch, user=user
                )
                if every:
                    writer = demo_spans.every_for(seed, prompt_ids(projects[0]))
                    if writer is not None:
                        writers.append(writer)
                    seed.picker = writer
                else:
                    seed.picker = demo_spans.picker_for(seed, span_units)
                seed.map_units = map_units
                seed.run()
                seeds.append(seed)
            support = seeds[0]
            prompt = seed_prompt(support)
            explained = [
                read_explanation_live(
                    support.project, seed_explanation(support, prompt)
                )
            ]
            steady = seed_steady_explanation(support, explained[0])
            if steady is not None:
                explained.append(steady)
            run = seed_report(support)
            compared = seed_compare(support, run, prompt)
            # Committed with the Topics rows, before ClickHouse is written: a
            # later --reset then finds whatever this run leaves there.
            demo_spans.note_run(seeds)

        if removed is not None:
            self.stdout.write(f"Removed {removed:,} rows of an earlier run.")
        for old, new in replaced:
            self.stdout.write(
                f"{new.name}: seeded again as project {new.id}. The copy before "
                f"it, {old.id}, is retired; its ClickHouse rows stay and keep "
                "costing storage and trace_dict memory."
            )
        for seed in seeds:
            counts = seed.counts
            assigned = sum(counts[f"assignments_{lens}"] for lens in MAP_LENSES)
            self.stdout.write(
                f"{seed.spec.name}: {counts['want_topics']} want topics, "
                f"{counts['subtopics']} subtopics, {counts['short_topics']} "
                f"falls-short topics, {counts['did_topics']} what-the-AI-did "
                f"groups, {counts['facts']:,} units "
                f"({counts['this_week']:,} this week), {assigned:,} "
                f"assignments, {counts['map_units']:,} with map vectors"
            )
        for line in lay_out_maps(seeds):
            self.stdout.write(line)
        markers = sum(seed.counts["markers"] for seed in seeds)
        self.stdout.write(
            f"Release markers: {markers}. Explanations: {len(explained)}. "
            f"Prompt versions: {len(prompt) - 1}. Reports: 1 "
            f"({run.sample_size:,} units)."
        )
        summary = (compared.result or {}).get("summary") or {}
        findings = len(summary.get("findings") or [])
        self.stdout.write(
            f'Compare report: "{compared.config.question}" over '
            f"{compared.sample_size:,} units, {findings} findings."
        )
        # The Topics rows are committed. ClickHouse comes after, so a refusal
        # there leaves them in place. A project kept from an earlier
        # --span-units run gets only the spans that are missing, and one that
        # gets no spans this run has that run's rows tombstoned.
        plans = demo_spans.plans(seeds, prompt)
        if not plans:
            self.stdout.write("ClickHouse: nothing written (--span-units 0).")
            self._stories(seeds)
            return
        if every:
            published = demo_spans.write_every(writers, timeline)
        else:
            published = demo_spans.publish(plans, timeline)
        for done in published:
            self.stdout.write(done.summary())
        if not every and not span_units:
            self.stdout.write(
                "ClickHouse: nothing written (--span-units 0); the rows of an "
                "earlier run were taken out."
            )
            self._stories(seeds)
            return
        from tracer.management.commands import _insights_demo_ask as demo_ask

        for done in published:
            self.stdout.write(done.backfill())
        note = align_cause(support.project, prompt)
        if note:
            self.stdout.write(note)
        # The snapshots' span lanes, read again now the spans are there.
        for line in relane_saved(support.project):
            self.stdout.write(line)
        # The evals' results on the spanned traces, which the eval filters
        # and Observe read (``scenarios.write_eval_results``).
        with transaction.atomic():
            for line in scenarios.write_eval_results(plans):
                self.stdout.write(line)
        starter = demo_ask.run_starter(organization, user)
        # A reviewer's scores on a share of the sessions, under the
        # project's annotation labels (``_insights_demo_annotations``).
        from tracer.management.commands import _insights_demo_annotations as notes

        with transaction.atomic():
            for line in notes.seed_annotations(plans, starter):
                self.stdout.write(line)
        for line in demo_ask.seed_asks(plans, timeline, starter):
            self.stdout.write(line)
        self.stdout.write(demo_ask.KEY_NOTE)
        # How the agent behaves with the release's prompt version and
        # without it, read from the spans by the explainer's own stage.
        line = scenarios.read_behaviour(explanation_id(support.project.id))
        if line:
            self.stdout.write(line)
        self._stories(seeds, plans)

    def _stories(self, seeds, plans=None) -> None:
        """The scenarios' Why stories, each asked of the explainer over the
        seeded data once it is all written (``scenarios.seed_stories``), and
        with the spans' ``plans`` the eval story's re-score."""
        for line in scenarios.seed_stories(seeds):
            self.stdout.write(line)
        # The eval's own change, read from its results as Observe reads them,
        # and its re-score over every unit's rows.
        for line in scenarios.seed_eval_story(seeds, plans):
            self.stdout.write(line)
