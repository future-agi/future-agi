"""Discovery (SPEC §7.3): full-text search, filters, the four sorts, and the publishers index."""

from __future__ import annotations

from collections.abc import Callable

from django.contrib.postgres.search import SearchQuery, SearchRank
from django.db.models import (
    CharField,
    Count,
    F,
    FloatField,
    Func,
    JSONField,
    Q,
    QuerySet,
    Sum,
    TextField,
    Value,
)
from django.db.models.functions import Cast, Coalesce

from omega_hub.errors import HubError
from omega_hub.models import Entry, Publisher
from omega_hub.services import counts, refs

SORTS = ("trending", "new", "likes", "installs")
KINDS = ("app", "agent", "team", "skill", "plugin", "mcp", "workflow")

PUBLISHED = (F("first_published_at").desc(nulls_last=True), "pk")
NEWEST = ("-latest_version__approved_at", *PUBLISHED)
ORDERS = {
    "new": PUBLISHED,
    "likes": ("-like_count", *NEWEST),
    "installs": ("-score", *NEWEST),
    "trending": ("-score", *NEWEST),
    # Ranked entries first; unranked ones after every ranked match (SPEC §3.3).
    "relevance": ("-ranked", "-rank", *NEWEST),
}


class Listing:
    """A list that is counted once and read one page at a time, so a page costs the same however long
    the list is. It offers what `paginate` uses: len() and a slice."""

    def __init__(self, total: int, read: Callable[[int, int], list]):
        self._total = total
        self._read = read

    def __len__(self) -> int:
        return self._total

    def __getitem__(self, part: slice) -> list:
        start, stop = part.start or 0, min(part.stop, self._total)
        return self._read(start, stop) if start < stop else []


def _base() -> QuerySet[Entry]:
    return Entry.objects.select_related(
        "publisher", "latest_version__remix_of__entry__publisher"
    ).filter(status=Entry.Status.LISTED, latest_version__isnull=False)


def _in_order(rows: QuerySet, ids: list) -> list:
    found = rows.in_bulk(ids)
    return [found[pk] for pk in ids if pk in found]


def _filtered(params: dict):
    qs = _base()
    if params.get("kind"):
        if params["kind"] not in KINDS:
            raise HubError(
                "OMEGA_HUB_INVALID", 400, f"kind is one of: {', '.join(KINDS)}"
            )
        qs = qs.filter(kind=params["kind"])
    if params.get("vendor"):
        qs = qs.filter(vendors__contains=[params["vendor"]])
    if params.get("noKey") in ("1", "true"):
        qs = qs.filter(no_key_needed=True)
    if params.get("tag"):
        qs = qs.filter(tags__contains=[params["tag"]])
    if params.get("tier"):
        qs = qs.filter(publisher__tier=params["tier"])
    if params.get("publisher"):
        qs = qs.filter(publisher__handle=params["publisher"])
    q = _words(params)
    if not q:
        return qs.filter(ranked=True)
    if "\x00" in q:
        raise HubError("OMEGA_HUB_INVALID", 400, "The search has a zero character.")
    named = _named(qs, q)
    if named is not None:
        return named
    # Each match is its own subquery: joined with `or` on the rows, the text index is not used.
    # Match with @@, never rank > 0 (non-matching phrases can have a tiny positive rank).
    return qs.filter(
        Q(pk__in=Entry.objects.filter(search_vector=_query(q)).values("pk"))
        | Q(name__icontains=q)
        | Q(publisher__in=Publisher.objects.filter(handle__icontains=q).values("pk"))
    )


def _named(qs, q: str):
    """The one entry that a copied reference names (`hub:publisher/name@1.0.0`, also without `hub:`
    or the version), or None when the words name none of these entries."""
    try:
        handle, name, _ = refs.parse_ref(q.removeprefix("hub:"))
    except HubError:
        return None
    found = qs.filter(publisher__handle=handle, name=name)
    return found if found.exists() else None


def _words(params: dict) -> str:
    return (params.get("q") or "").strip()


def _query(q: str) -> SearchQuery:
    return SearchQuery(q, config="english", search_type="websearch")


def browse(params: dict) -> tuple[Listing, str, dict]:
    """(entries, the order applied, how many of each kind): the order is one of SORTS, or "relevance"
    for a text search. The numbers per kind leave the chosen kind out, so every kind shows its own."""
    wanted = params.get("sort") or None
    if wanted is not None and wanted not in SORTS:
        raise HubError("OMEGA_HUB_INVALID", 400, f"sort is one of: {', '.join(SORTS)}")
    entries = _filtered(params)
    every_kind = _filtered({**params, "kind": None}).order_by().values_list("kind")
    kinds = dict(every_kind.annotate(n=Count("pk")))
    chosen = params.get("kind")
    total = kinds.get(chosen, 0) if chosen else sum(kinds.values())
    q = _words(params)
    sort: str = wanted or "trending"
    if q:
        sort = "relevance"
        entries = entries.alias(rank=SearchRank(F("search_vector"), _query(q)))
    elif sort == "installs":
        entries = entries.alias(score=_score(counts.downloads_by_entry(30)))
    elif sort == "trending":
        entries = entries.alias(score=_score(counts.trending_scores()))
        # A browse that names no sort (HUB-24) opens on Trending once any of these entries has a
        # Trending score above zero, and on New until then: Trending over all-zero counts is an
        # arbitrary order (launch day shows every count as zero).
        if wanted is None and not entries.filter(score__gt=0).exists():
            sort = "new"
    ids = entries.order_by(*ORDERS[sort]).values_list("pk", flat=True)
    return (
        Listing(total, lambda start, stop: _in_order(_base(), list(ids[start:stop]))),
        sort,
        {kind: kinds.get(kind, 0) for kind in KINDS},
    )


def _score(scores: dict) -> Coalesce:
    """The entry's number in `scores`, or 0, for the database to sort by."""
    by_id = Value({str(pk): score for pk, score in scores.items()}, JSONField())
    found = Func(
        by_id, Cast("pk", TextField()), template="(%(expressions)s)", arg_joiner=" ->> "
    )
    return Coalesce(Cast(found, FloatField()), 0.0)


class _Unnest(Func):
    function = "unnest"
    set_returning = True
    output_field = CharField()


def tag_counts() -> list[dict]:
    totals = _base().order_by().values(tag=_Unnest("tags")).annotate(count=Count("pk"))
    return sorted(totals, key=lambda row: (-row["count"], row["tag"]))


def remixes_of(entry: Entry) -> QuerySet[Entry]:
    return _base().filter(latest_version__remix_of__entry=entry).exclude(pk=entry.pk)


def publisher_totals(publishers) -> dict:
    """Per publisher: listed entries, likes and 30-day installs over ranked entries (SPEC §3.3)."""
    ids = [p.pk for p in publishers]
    entries = _base().order_by().filter(publisher__in=ids)
    listed = {
        row["publisher_id"]: row
        for row in entries.values("publisher_id").annotate(
            n=Count("pk"), liked=Sum("like_count", filter=Q(ranked=True))
        )
    }
    installs = counts.downloads_by_publisher(30, entries.filter(ranked=True))
    none = {"n": 0, "liked": 0}
    return {
        pk: {
            "entryCount": listed.get(pk, none)["n"],
            "likes": listed.get(pk, none)["liked"] or 0,
            "installs30d": installs.get(pk, 0),
        }
        for pk in ids
    }


def list_publishers(params: dict) -> Listing:
    qs = Publisher.objects.filter(
        first_published_at__isnull=False, suspended_at__isnull=True
    )
    if params.get("tier"):
        qs = qs.filter(tier=params["tier"])
    if (params.get("sort") or "installs") == "new":
        ids = list(
            qs.order_by("-first_published_at", "handle").values_list("pk", flat=True)
        )
    else:
        installs = counts.downloads_by_publisher(30, _base().filter(ranked=True))
        rows = sorted(
            qs.values_list("pk", "handle"),
            key=lambda row: (-installs.get(row[0], 0), row[1]),
        )
        ids = [pk for pk, _ in rows]
    return Listing(
        len(ids),
        lambda start, stop: _in_order(Publisher.objects.all(), ids[start:stop]),
    )
