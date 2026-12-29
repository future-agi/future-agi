"""Possible new topics, found once a night (C5).

The units of the last 7 days that fit no topic of a lens (its "Other" pool)
are clustered. A cluster becomes a ``TopicReviewItem`` for a person to add,
merge or ignore when it is large enough (at least max(20, 1% of the week's
units that the lens's question applies to, ``assign.taking_part``)) and it
grew against the 7 days before: an exact conditional binomial test of this
week's count against last week's (the Poisson rate test), with
Benjamini-Hochberg q below 0.1 across the lens's clusters.

A suggestion a person ignored keeps its centroid and holds back any group
within cosine 0.9 of it, unless the group has doubled since; a merged one
holds back such groups for good, since the refit already moves them. An open
suggestion within 0.9 is updated in place rather than proposed twice.

Names come from the thinking model through ``naming.name_group``; when the
organization may not use the models, from the group's most distinctive
words. Naming spend is logged, never billed: Topics bills per unit read.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import numpy as np
import structlog
from django.db import transaction
from django.utils import timezone

from ee.agenthub.topics import assign, embed
from ee.agenthub.topics.naming import is_leftover, is_word_list
from tracer.services.topics import night, store

logger = structlog.get_logger(__name__)

MAP_ONLY_LENS = "did"
SHORT = "short"
WEEK = timedelta(days=7)
DAILY_DAYS = 14
MIN_GROUP = 20
MIN_SHARE = 0.01
MAX_POOL = 5000
MIN_CLUSTER = 5
Q_THRESHOLD = 0.1
SAME_GROUP = 0.9
INSIDE_TEXTS = 24
OUTSIDE_TEXTS = 10
QUOTES_KEPT = 2
QUOTE_CHARS = 200
KEYWORDS = 3
LANGUAGE_CHARS = 40
_WORD = re.compile(r"[a-z0-9][a-z0-9'-]*", re.I)
_STOP = frozenset(
    "a an and are as at be but by can did do does for from had has have he her "
    "his how i if in into is it its me my no not of on or our she so than that "
    "the their them then there they this to too us was we were what when where "
    "which who why will with you your user users agent asked ask wants want".split()
)


def _unit(vector) -> np.ndarray | None:
    if vector is None:
        return None
    array = np.asarray(vector, dtype=float)
    if array.ndim != 1 or array.size == 0 or not np.all(np.isfinite(array)):
        return None
    length = float(np.linalg.norm(array))
    return array / length if length else None


def _min_sim(model: str) -> float:
    table = getattr(embed, "ASSIGN_MIN_SIM", {"hash-v1": 0.30, "*": 0.55})
    return float(table.get(model, table.get("*", 0.55)))


def _stable(value) -> str:
    return hashlib.sha1(str(value).encode()).hexdigest()


def _text(fact, lens: str) -> str:
    reading = (fact.lens_readings or {}).get(lens) or {}
    label = str(reading.get("label") or "").strip()
    answer = str(reading.get("answer") or "").strip()
    if label and answer:
        return f"{label}. {answer}"
    return label or answer or str(fact.summary or "").strip()


def _pool(project, lens: str, window, model: str) -> tuple[list, float]:
    """The window's unsorted facts with a vector of the current model, at
    most MAX_POOL of them picked by a stable hash of the unit id (so memory
    stays bounded), and the factor that scales the sample's counts back to
    the whole pool's."""
    from django.db.models.functions import MD5

    rows = store.assignments(project, lens, window=window).filter(
        night.unsorted(project, lens),
        fact__embed_model=model,
        fact__embeddings__has_key=lens,
    )
    # "No shortfall" is an answer thousands give, and no group of theirs.
    rows = assign.taking_part(rows, lens)
    total = rows.count()
    if not total:
        return [], 1.0
    rows = rows.select_related("fact")
    if total > MAX_POOL:
        rows = rows.annotate(order_hash=MD5("unit_id")).order_by(
            "order_hash", "unit_id"
        )[:MAX_POOL]
    kept = []
    seen = 0
    for row in rows.iterator(chunk_size=500):
        fact = row.fact
        if fact is None:
            continue
        seen += 1
        reading = (fact.lens_readings or {}).get(lens) or {}
        answer = str(reading.get("answer") or "")
        if not assign.takes_part(lens, answer, bool(fact.failure_present)):
            continue
        vector = _unit((fact.embeddings or {}).get(lens))
        if vector is not None:
            kept.append((fact, vector))
    if not kept:
        return [], 1.0
    return kept, max(1.0, total / seen)


def binomial_p(k1: int, k0: int) -> float:
    """One-sided p that this week's ``k1`` exceeds last week's ``k0`` under
    equal rates: P(X >= k1) for X ~ Binomial(k1 + k0, 1/2)."""
    if k1 <= k0:
        return 1.0
    from scipy.stats import binom

    return float(binom.sf(k1 - 1, k1 + k0, 0.5))


def _bh(pvalues: list[float]) -> list[float]:
    bh: Callable[[list[float]], list[float]] | None
    try:
        from tracer.services.topics.stats import bh
    except ImportError:
        bh = None
    if bh is not None:
        return list(bh(pvalues))
    n = len(pvalues)
    order = sorted(range(n), key=lambda i: pvalues[i])
    q = [1.0] * n
    running = 1.0
    for rank in range(n, 0, -1):
        index = order[rank - 1]
        running = min(running, pvalues[index] * n / rank)
        q[index] = min(1.0, running)
    return q


def _tokens(text: str) -> list[str]:
    words = [w.lower() for w in _WORD.findall(text or "")]
    words = [w for w in words if w not in _STOP and len(w) > 1]
    return words + [f"{a} {b}" for a, b in zip(words, words[1:], strict=False)]


def keyword_name(inside: list[str], outside: list[str]) -> str:
    """The 2-3 terms most distinctive of ``inside`` against ``outside``, by
    log-odds with an informative prior, joined " · "."""
    here = Counter(t for text in inside for t in set(_tokens(text)))
    rest = Counter(t for text in outside for t in set(_tokens(text)))
    if not here:
        return ""
    n_here, n_rest = max(1, len(inside)), max(1, len(outside))
    scored = []
    for term, count in here.items():
        if count < 2 and len(inside) > 2:
            continue
        other = rest.get(term, 0)
        odds_here = (count + 0.5) / (n_here - count + 0.5)
        odds_rest = (other + 0.5) / (n_rest - other + 0.5)
        scored.append((math.log(odds_here) - math.log(odds_rest), count, term))
    scored.sort(key=lambda s: (-s[0], -s[1], s[2]))
    chosen: list[str] = []
    for _, _, term in scored:
        # A bigram and its own words say the same thing once.
        words = set(term.split())
        if any(words & set(kept.split()) for kept in chosen):
            continue
        chosen.append(term)
        if len(chosen) == KEYWORDS:
            break
    return " · ".join(chosen)


def _question(lens: str, config) -> str:
    for entry in (config.lenses if config else None) or []:
        if isinstance(entry, dict) and entry.get("id") == lens:
            question = str(entry.get("question") or "").strip()
            if question:
                return question
    from ee.agenthub.insights import facets
    from ee.agenthub.topics import summarise

    built_in = summarise.BUILT_IN.get(lens)
    if built_in and built_in in facets.LENSES:
        return facets.LENSES[built_in].title
    return lens


def _language(config, facts: list) -> str:
    chosen = " ".join(str(getattr(config, "naming_language", "") or "").split())
    if chosen:
        return chosen[:LANGUAGE_CHARS]
    spoken = Counter(
        " ".join(str(f.language or "").split())
        for f in facts
        if str(f.language or "").strip()
    )
    return spoken.most_common(1)[0][0][:LANGUAGE_CHARS] if spoken else ""


def context_for(lens: str, config, members: list) -> str:
    lines = [f"Report question: {_question(lens, config)}"]
    language = _language(config, members)
    if language:
        lines.append(f"Write every name and description in {language}.")
    return "\n".join(lines)


def daily_counts(weighted: list, now) -> list[int]:
    """Units per UTC day over the 14 days ending yesterday, oldest first,
    from (fact, weight) pairs: each sampled fact stands for ``weight``
    units."""
    today = now.date()
    first = today - timedelta(days=DAILY_DAYS)
    counts = [0.0] * DAILY_DAYS
    for fact, weight in weighted:
        if fact.started_at is None:
            continue
        index = (fact.started_at.astimezone(now.tzinfo).date() - first).days
        if 0 <= index < DAILY_DAYS:
            counts[index] += weight
    return [int(round(c)) for c in counts]


def _quotes(members_by_nearness: list) -> list[dict]:
    kept = []
    for fact in members_by_nearness:
        quotes = fact.quotes or []
        first = quotes[0] if quotes else None
        text = first.get("quote") if isinstance(first, dict) else first
        text = " ".join(str(text or "").split())[:QUOTE_CHARS]
        if text:
            kept.append({"quote": text, "session_id": str(fact.unit_id)})
        if len(kept) == QUOTES_KEPT:
            break
    return kept


def merge_close(matrix: np.ndarray, groups: list) -> list[dict]:
    """k-means over √n clusters splits one coherent group into several;
    groups whose centres sit within cosine 0.9 of each other (the same
    group, as the suppression rule reads it) are joined again. Returns
    [{"members", "centre"}]."""
    found: list[dict[str, Any]] = []
    for members in groups:
        centre = _unit(matrix[members].mean(axis=0)) if len(members) else None
        if centre is not None:
            found.append({"members": np.asarray(members), "centre": centre})
    joined = True
    while joined and len(found) > 1:
        joined = False
        for a in range(len(found)):
            for b in range(a + 1, len(found)):
                if float(found[a]["centre"] @ found[b]["centre"]) >= SAME_GROUP:
                    members = np.concatenate([found[a]["members"], found[b]["members"]])
                    found[a] = {
                        "members": np.sort(members),
                        "centre": _unit(matrix[members].mean(axis=0)),
                    }
                    del found[b]
                    joined = True
                    break
            if joined:
                break
    return found


def _nearest_topic(project, lens: str, centre: np.ndarray, model: str):
    _, centroids = store.active_centroids(project, lens)
    best = None
    for row in centroids:
        topic = row.topic
        if topic is None or not night.is_sorted_into(topic):
            continue
        if (row.embed_model or "") != model:
            continue
        vector = _unit(row.vector)
        if vector is None or vector.shape != centre.shape:
            continue
        similarity = float(vector @ centre)
        if best is None or similarity > best[0]:
            best = (similarity, topic)
    return best[1] if best else None


def _close(item, centre: np.ndarray) -> bool:
    vector = _unit(item.centroid or None)
    return (
        vector is not None
        and vector.shape == centre.shape
        and float(vector @ centre) >= SAME_GROUP
    )


def _name(
    inside, outside, context: str, model_allowed: bool, spend=None
) -> tuple[str, str]:
    if not model_allowed:
        return keyword_name(inside, outside), ""
    from ee.agenthub.insights.llm import Spend
    from ee.agenthub.topics import naming

    spend = spend or Spend()
    name, description, _ = naming.name_group(
        inside, outside, context=context, spend=spend
    )
    logger.info("topics_emerging_named", cost_usd=round(spend.cost_usd, 6))
    return name, description


def _store_item(
    project,
    lens: str,
    members: list,
    prior: list,
    fields: dict,
    *,
    item_id=None,
    **named,
):
    """Stores the suggestion found in ``members`` (nearest first; ``prior``
    holds last week's near it): the open item ``item_id``, or a new one with
    ``named``. Returns it, or None when nothing was stored.

    The run loaded the units and the open items before it asked a model for
    names, and either may have changed since. So the project is taken first,
    as a removal takes it: a unit removed meanwhile is no longer quoted or
    counted as one the item was found in, and an item a person has decided is
    left as it is. Only what the run found is written."""
    from tracer.models.topics import TopicReviewItem, TopicReviewState

    with transaction.atomic():
        store.lock_project(project)
        ids = [fact.pk for fact in (*members, *prior)]
        live = set(store.facts(project).filter(pk__in=ids).values_list("pk", flat=True))
        members = [fact for fact in members if fact.pk in live]
        if not members:
            return None
        first_seen = min(
            (f.started_at for f in members if f.started_at is not None), default=None
        )
        fields = {**fields, "quotes": _quotes(members)}
        if item_id is None:
            item = TopicReviewItem.objects.create(
                project=project,
                lens=lens,
                first_seen=first_seen,
                state=TopicReviewState.OPEN,
                **fields,
                **named,
            )
        else:
            still_open = (
                TopicReviewItem.no_workspace_objects.select_for_update()
                .filter(pk=item_id, state=TopicReviewState.OPEN)
                .first()
            )
            if still_open is None:
                return None
            item = still_open
            if first_seen is not None and (
                item.first_seen is None or first_seen < item.first_seen
            ):
                fields["first_seen"] = first_seen
            for key, value in fields.items():
                setattr(item, key, value)
            item.save(update_fields=[*fields, "updated_at"])
        # The units it was found in, this week's and last week's near it:
        # adding or merging it takes exactly these (``store.mark_suggestion``).
        found_in = [pk for pk in ids if pk in live]
        store.mark_suggestion(project, lens, found_in, item.id)
    return item


def find_emerging(project_id, lens: str, *, model_allowed: bool = True) -> list:
    """C5 for one lens: the review items written or updated tonight."""
    from ee.agenthub.insights.llm import Spend
    from tracer.models.project import Project
    from tracer.models.topics import TopicConfig, TopicReviewItem, TopicReviewState

    if lens == MAP_ONLY_LENS:
        return []
    project = Project.no_workspace_objects.get(id=project_id)
    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    now = timezone.now()
    week = (now - WEEK, now)
    prior = (now - 2 * WEEK, now - WEEK)
    rows = store.assignments(project, lens, window=week)
    in_none = night.unsorted(project, lens)
    unsorted = assign.taking_part(rows.filter(in_none), lens)
    week_total = rows.exclude(in_none).count() + unsorted.count()
    threshold = max(MIN_GROUP, math.ceil(MIN_SHARE * week_total))
    basic = bool(getattr(config, "basic_only", False))
    model_allowed = model_allowed and not basic
    model = getattr(config, "embed_model", "")
    if not model:
        probe_options: dict[str, Any] = {"local_only": True} if basic else {}
        _, model = embed.embed_texts(["topics emerging probe"], **probe_options)

    pool, scale = _pool(project, lens, week, model)
    if len(pool) * scale < threshold:
        return []
    facts = [fact for fact, _ in pool]
    from ee.agenthub.topics import billing

    matrix = np.stack([vector for _, vector in pool])

    from ee.agenthub.insights import clustering

    labels = clustering.kmeans(
        matrix, clustering.base_cluster_count(len(pool)), min_size=MIN_CLUSTER
    )
    clusters = merge_close(
        matrix, [np.where(labels == label)[0] for label in sorted(set(labels.tolist()))]
    )
    if not clusters:
        return []

    floor = _min_sim(model)
    prior_pool, prior_scale = _pool(project, lens, prior, model)
    if model_allowed:
        try:
            model_allowed = not billing.cap_reached(
                project.organization, project, n_units=min(len(facts), 50)
            )
        except billing.CreditCheckUnavailable:
            logger.warning(
                "topics_emerging_credit_check_unavailable", project_id=str(project.id)
            )
            model_allowed = False
    # Last week's unsorted units, each given to the nearest cluster when it
    # is close enough: the growth test's k0 and the first week of the bars.
    prior_members: list[list] = [[] for _ in clusters]
    if prior_pool:
        centres = np.stack([c["centre"] for c in clusters])
        for fact, vector in prior_pool:
            if vector.shape[0] != centres.shape[1]:
                continue
            sims = centres @ vector
            best = int(np.argmax(sims))
            if float(sims[best]) >= floor:
                prior_members[best].append(fact)
    for index, cluster in enumerate(clusters):
        cluster["prior"] = prior_members[index]
        cluster["k1"] = int(round(len(cluster["members"]) * scale))
        cluster["k0"] = int(round(len(prior_members[index]) * prior_scale))
        cluster["p"] = binomial_p(cluster["k1"], cluster["k0"])
    for cluster, q in zip(clusters, _bh([c["p"] for c in clusters]), strict=True):
        cluster["q"] = q

    decided = list(
        TopicReviewItem.no_workspace_objects.filter(
            project=project, lens=lens, embed_model=model
        ).exclude(centroid=[])
    )
    written = []
    total_spend = Spend()
    for cluster in clusters:
        k1, k0, centre = cluster["k1"], cluster["k0"], cluster["centre"]
        if k1 < threshold or k1 <= k0 or cluster["q"] >= Q_THRESHOLD:
            continue
        if any(
            _close(item, centre)
            and (
                item.state == TopicReviewState.MERGED
                or (
                    item.state == TopicReviewState.IGNORED
                    and k1 < 2 * int(item.sessions or 0)
                )
            )
            for item in decided
        ):
            continue
        members = cluster["members"]
        nearness = matrix[members] @ centre
        ordered = [facts[i] for i in members[np.argsort(-nearness, kind="stable")]]
        outside_index = np.setdiff1d(np.arange(len(facts)), members)
        outside_order = outside_index[
            np.argsort(-(matrix[outside_index] @ centre), kind="stable")
        ]
        inside = [t for f in ordered[:INSIDE_TEXTS] if (t := _text(f, lens))]
        outside = [
            t for i in outside_order[:OUTSIDE_TEXTS] if (t := _text(facts[i], lens))
        ]
        fields = {
            "sessions": k1,
            "daily": daily_counts(
                [(facts[i], scale) for i in members]
                + [(fact, prior_scale) for fact in cluster["prior"]],
                now,
            ),
            "centroid": [float(x) for x in centre],
            "embed_model": model,
            "centroid_ref": f"{model}:{_stable(centre.round(6).tolist())[:12]}",
            "merge_suggestion": _nearest_topic(project, lens, centre, model),
        }
        existing = next(
            (
                item
                for item in decided
                if item.state == TopicReviewState.OPEN and _close(item, centre)
            ),
            None,
        )
        context = context_for(lens, config, ordered)
        if existing is not None:
            # One named by its words, when the model could not name it, is
            # named again on the first night it can.
            if model_allowed and is_word_list(
                existing.proposed_name, existing.description
            ):
                name, description = _name(
                    inside, outside, context, model_allowed, total_spend
                )
                name = " ".join(str(name or "").split())[:255]
                if name and not is_leftover(name) and not is_word_list(name):
                    fields.update(proposed_name=name, description=description or "")
            item = _store_item(
                project, lens, ordered, cluster["prior"], fields, item_id=existing.id
            )
            if item is not None:
                decided[decided.index(existing)] = item
                written.append(item)
            continue
        name, description = _name(inside, outside, context, model_allowed, total_spend)
        name = " ".join(str(name or "").split())[:255]
        if not name or is_leftover(name):
            continue
        item = _store_item(
            project,
            lens,
            ordered,
            cluster["prior"],
            fields,
            proposed_name=name,
            description=description or "",
        )
        if item is not None:
            decided.append(item)
            written.append(item)
    logger.info(
        "topics_emerging",
        project_id=str(project.id),
        lens=lens,
        clusters=len(clusters),
        written=len(written),
    )
    if total_spend.cost_usd > 0:
        from ee.agenthub.topics import billing

        billing.charge_units(
            project.organization,
            project,
            min(len(facts) + len(prior_pool), 50),
            total_spend,
            f"emerging:{project.id}:{lens}:{week[0].date().isoformat()}",
        )
    return written
