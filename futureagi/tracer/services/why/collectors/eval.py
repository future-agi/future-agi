"""Eval lane: new default versions of the evals a project runs, from Evals,
and changes to the definition its eval rows were scored with."""

from datetime import timedelta
from time import monotonic

import structlog
from django.db.models import Case, Count, F, Q, Value, When

from accounts.models.organization import Organization
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplateVersion
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.why import RESCORE_CONFIG_KEY
from tracer.services.clickhouse.eval_logger_table import eval_logger_source
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.clickhouse.v2.query_builders.why_events import (
    EVAL_HASH_COLUMNS,
    eval_hash_column_query,
    eval_hash_query,
)
from tracer.services.why import gate, lanes

FROM_EVALS = "from Evals"
# The definition hash could not be read, so only new versions are.
FROM_VERSIONS = "from Evals (versions)"
# A table found without the hash columns is looked at again after this many
# seconds; one found with them never is (nothing drops them while the process
# runs).
RECHECK_SECONDS = 300.0
# The name an eval reads by when neither its config nor a template the
# project may read names it.
UNNAMED = "Eval"
# A definition a config used before counts as back once it leads this many
# hours with rows in a row, with at least this share of each.
SETTLE_HOURS = 2
SETTLE_SHARE = 0.5
# Without the time the new hash first scored a row (a version from an
# earlier chart chunk), a version counts up to the end of the hash's first
# hour.
HOUR = timedelta(hours=1)

logger = structlog.get_logger(__name__)

# Per-process answers about the hash columns, by eval logger table.
_present: set[str] = set()
_absent_until: dict[str, float] = {}


def _has_hash_column(table: str, run) -> bool:
    """Whether ``table`` has every column of ``EVAL_HASH_COLUMNS``. A lookup
    that fails reads as no column, and is tried again after
    ``RECHECK_SECONDS``."""
    if table in _present:
        return True
    if monotonic() < _absent_until.get(table, 0.0):
        return False
    try:
        rows = run(*eval_hash_column_query(table))
    except Exception:
        # Any failed lookup, whatever raised it, reads as no column until the
        # next recheck.
        logger.exception("why_eval_hash_probe_failed", table=table)
        _absent_until[table] = monotonic() + RECHECK_SECONDS
        return False
    if not rows:
        # No cluster answered, so there is nothing to remember.
        return False
    if int(rows[0]["n"]) >= len(EVAL_HASH_COLUMNS):
        _present.add(table)
        return True
    _absent_until[table] = monotonic() + RECHECK_SECONDS
    return False


def _workspace_scope(project, prefix="") -> Q:
    """Rows in a workspace the project sees: its own, or none. A project
    without a workspace sees its organization's default workspace, or none."""
    unscoped = Q(**{f"{prefix}workspace__isnull": True})
    if project.workspace_id:
        return unscoped | Q(**{f"{prefix}workspace_id": project.workspace_id})
    return unscoped | Q(
        **{
            f"{prefix}workspace__is_default": True,
            f"{prefix}workspace__organization_id": project.organization_id,
        }
    )


def _template_scope(project, prefix="") -> Q:
    """Eval templates the project may read, by the rule eval groups apply: a
    system template, or its organization's own in a workspace it sees."""
    own = Q(
        **{
            f"{prefix}owner": OwnerChoices.USER.value,
            f"{prefix}organization_id": project.organization_id,
        }
    )
    system = Q(**{f"{prefix}owner": OwnerChoices.SYSTEM.value})
    return system | (own & _workspace_scope(project, prefix))


def _configs(project, config_id=None) -> dict[str, dict]:
    """The project's live eval configs by id, with the name each reads by:
    its own, else its template's when the project may read that template.
    A re-score's own copies are left out. More than ``lanes.MAX_KEYS`` raise
    ``lanes.TooManyKeys``."""
    live = CustomEvalConfig.no_workspace_objects.filter(
        project_id=project.pk, deleted=False
    ).exclude(config__has_key=RESCORE_CONFIG_KEY)
    if config_id is not None:
        live = live.filter(id=config_id)
    readable = _template_scope(project, "eval_template__")
    template_name = Case(
        When(readable, then=F("eval_template__name")), default=Value("")
    )
    fields = ("id", "name", "eval_template_id", "template_name")
    rows = list(
        live.annotate(template_name=template_name)
        .order_by("id")
        .values(*fields)[: lanes.MAX_KEYS + 1]
    )
    if len(rows) > lanes.MAX_KEYS:
        raise lanes.TooManyKeys(f"more than {lanes.MAX_KEYS} eval configs")
    return {
        str(row["id"]): {
            "id": str(row["id"]),
            "name": row["name"] or row["template_name"] or UNNAMED,
            "template_id": row["eval_template_id"],
        }
        for row in rows
    }


def _version_scope(project) -> Q:
    """Versions the project may read: of a live template it may read, made
    for its organization (or for none), in a workspace it sees."""
    organization = project.organization_id
    made_for = Q(organization__isnull=True) | Q(organization_id=organization)
    return (
        _template_scope(project, "eval_template__")
        & made_for
        & _workspace_scope(project)
        & Q(deleted=False, eval_template__deleted=False)
    )


def _event(config, key, at, label, ref, ramp=None, **diff) -> dict:
    found = lanes.event(
        "eval", f"{config['id']}:{key}", at, label, FROM_EVALS, ref, ramp
    )
    found["diff"] = {"config_id": config["id"], **diff}
    return found


def _version_events(project, configs, start, end) -> list[dict]:
    """One event per eval config whose template's default version now, the
    one traces are scored with, was made in ``[start, end)``.

    Which version was the default when is not recorded: a version that is
    not the default now may have been, or may have been saved only for a
    dataset column. So such a version is not an event, even one that was the
    default in the window and was replaced after it (with the hash read, its
    change still shows as a settings change). A version made the default
    some time after it was made reads as landing when it was made. The
    version before is named only when it is the single earlier version. More
    than ``lanes.MAX_NEW_KEYS`` events raise ``lanes.TooManyKeys`` before
    any event is built."""
    by_template: dict = {}
    for config in configs.values():
        by_template.setdefault(config["template_id"], []).append(config)
    scope = Q(eval_template_id__in=list(by_template)) & _version_scope(project)
    versions = EvalTemplateVersion.objects.filter(scope)
    fields = ("id", "eval_template_id", "version_number", "created_at")
    made = list(
        versions.filter(is_default=True, created_at__gte=start, created_at__lt=end)
        .order_by("eval_template_id")
        .values(*fields)[: lanes.MAX_NEW_KEYS + 1]
    )
    changes = sum(len(by_template[row["eval_template_id"]]) for row in made)
    if changes > lanes.MAX_NEW_KEYS:
        raise lanes.TooManyKeys(f"{changes} eval version changes")
    if not made:
        return []
    below = Q()
    for row in made:
        below |= Q(
            eval_template_id=row["eval_template_id"],
            version_number__lt=row["version_number"],
        )
    earlier = versions.filter(below)
    counts = dict(
        earlier.order_by()
        .values("eval_template_id")
        .annotate(n=Count("id"))
        .values_list("eval_template_id", "n")
    )
    single = [template_id for template_id, n in counts.items() if n == 1]
    alone = earlier.filter(eval_template_id__in=single)
    previous = {
        row["eval_template_id"]: (str(row["id"]), row["version_number"])
        for row in alone.values("id", "eval_template_id", "version_number")
    }
    found: list[dict] = []
    for version in made:
        template_id, new = version["eval_template_id"], str(version["id"])
        number = version["version_number"]
        if not counts.get(template_id) and (number or 0) <= 1:
            # A template's very first version: a new eval, not a change to
            # how anything was scored.
            continue
        before = previous.get(template_id)
        for config in by_template[template_id]:
            found.append(
                _event(
                    config,
                    new,
                    version["created_at"],
                    f"{config['name']} v{number}",
                    f"{config['id']}:{new}",
                    old_version_id=before[0] if before else None,
                    new_version_id=new,
                    version=number,
                    # The version a revert goes back to, as its menu names it.
                    old_version=before[1] if before else None,
                )
            )
    return found


def _hash_of(row) -> str:
    return str(row["definition_hash"] or "")


def _seen(row) -> tuple:
    return lanes.utc(row["hour"]), int(row["n"])


def _returns(rows, start) -> list[tuple]:
    """``(hash, hour, ramp)`` for each hash used before that settles from a
    window hour after another hash settled: a config scored once more with a
    definition it used before. A hash was used before once it settled, or
    once it had rows, however few, in the hours ``lanes.appeared`` reads as
    before the window, so it is not new there.

    The hash with the most of an hour's rows leads it, and a tie keeps the
    hash that led before. A hash settles once it leads ``SETTLE_HOURS``
    hours with rows in a row, with at least ``SETTLE_SHARE`` of each, so a
    stray row or a steady mix of two definitions is not a change; a return
    in the last hours read shows once it has held that long. The first hash
    to settle is not a change."""
    start = lanes.utc(start)
    hours, shares = lanes.hourly_shares(rows, _hash_of)
    window = [hour for hour in hours if hour >= start]
    # The hours ``lanes.appeared`` reads as before the window.
    before = [hour for hour in hours if hour < start] or window[:1]
    used = {key for key in shares if any(hour in shares[key] for hour in before)}
    found: list[tuple] = []
    # No hash is "": rows without one only count toward their hour.
    current = leader = ""
    held: list = []
    for hour in hours:
        present = {
            key: by_hour[hour] for key, by_hour in shares.items() if hour in by_hour
        }
        if not present:
            continue
        top = max(present.values())
        if present.get(leader) != top:
            leader = min(key for key, share in present.items() if share == top)
            held = []
        if top < SETTLE_SHARE:
            held = []
            continue
        held.append(hour)
        if len(held) < SETTLE_HOURS or leader == current:
            continue
        if current and leader in used and held[0] >= start:
            ramp = [
                {"t": t, "share": round(shares[leader].get(t, 0.0), 4)}
                for t in window
                if t >= held[0]
            ]
            found.append((leader, held[0], ramp))
        current = leader
        used.add(leader)
    return found


def _first_scored(config_rows, key, hour):
    """When the first row queued in ``hour`` and scored with ``key`` was
    scored."""
    return min(
        lanes.utc(row["first_at"])
        for row in config_rows
        if _hash_of(row) == key and lanes.utc(row["hour"]) == hour
    )


def rollout_version(versions, config_id, since, first, scored=None):
    """The latest version still available to explain a hash transition: one
    of ``config_id`` with no ramp yet, made from ``since`` (the last hour
    scored with the old hash) up to ``scored`` (when the first row was scored
    with the new one), or, when that is not known, before the end of
    ``first``, the new hash's first hour."""

    def fits(at):
        if scored is not None:
            return since <= at <= scored
        return since <= at < first + HOUR

    return max(
        (
            event
            for event in versions
            if event["diff"]["config_id"] == config_id
            and event["ramp"] is None
            and fits(lanes.utc(event["at"]))
        ),
        key=lambda event: lanes.utc(event["at"]),
        default=None,
    )


def _hash_events(
    configs, start, end, run, table, versions, settings_since=None
) -> list[dict]:
    """Changes to the definition hash of each config's scored eval rows: a
    hash new in the window, or one used before that settles after another
    did (``_returns``). A change gives its ramp to the event of a
    version made between the last hour scored with the old hash and the
    first row scored with the new one; any other change is a settings
    change. The
    first hash a config's rows carry is not a change: the hash only started
    to be recorded. ``settings_since`` (see ``collect``) is filled in for a
    settings change whose old hash was last scored before ``start``."""
    rows = run(*eval_hash_query(list(configs), start - lanes.LOOKBACK, end, table))
    hashes = {(str(row["config_id"]), _hash_of(row)) for row in rows if _hash_of(row)}
    if len(hashes) > lanes.MAX_KEYS:
        raise lanes.TooManyKeys(f"{len(hashes)} eval definitions")
    by_config: dict[str, list[dict]] = {}
    for row in rows:
        by_config.setdefault(str(row["config_id"]), []).append(row)
    found: list[dict] = []
    for config_id, config_rows in sorted(by_config.items()):
        config = configs.get(config_id)
        if config is None:
            continue
        changes = lanes.appeared(config_rows, _hash_of, start)
        changes += _returns(config_rows, start)
        for key, first, ramp in changes:
            earlier = [
                row
                for row in config_rows
                if _hash_of(row) not in ("", key) and lanes.utc(row["hour"]) < first
            ]
            if not earlier:
                continue
            last = max(earlier, key=_seen)
            since = lanes.utc(last["hour"])
            scored = _first_scored(config_rows, key, first)
            event = rollout_version(versions, config_id, since, first, scored)
            if event is not None:
                event["ramp"] = ramp
                event["diff"].update(old_hash=_hash_of(last), new_hash=key)
                continue
            settings = _event(
                config,
                key[:12],
                first,
                f"{config['name']} settings",
                config_id,
                ramp,
                old_version_id=None,
                new_version_id=None,
                old_hash=_hash_of(last),
                new_hash=key,
            )
            if settings_since is not None and since < start:
                settings_since[settings["id"]] = since
            found.append(settings)
    return found


def collect(
    project, start, end, run, *, config_id=None, settings_since=None
) -> tuple[str, list[dict]]:
    """The lane's origin ("" when the explainer is off for the project's
    organization, or the project has no live eval config) and its events.

    With the explainer off nothing is read; the switch is decided from the
    project's organization id alone. More than ``lanes.MAX_NEW_KEYS`` version
    events raise ``lanes.TooManyKeys`` before ClickHouse is asked anything.
    The definition hash is read only where the eval logger table has the
    hash columns, from ``lanes.LOOKBACK`` before ``start``, so a hash already
    in use then is not new; without them, or when the hash read runs out of
    budget, the lane reads versions only. More than ``lanes.MAX_NEW_KEYS``
    changes in all raise ``lanes.TooManyKeys``. ``config_id`` reads one eval
    config only. When supplied, ``settings_since`` keeps the last old-hash
    hour for each unpaired transition whose version could be in a preceding
    chart chunk.
    """
    if not project.organization_id:
        return "", []
    if not gate.enabled_for(Organization(pk=project.organization_id)):
        return "", []
    configs = _configs(project, config_id)
    if not configs:
        return "", []
    events = _version_events(project, configs, start, end)
    table, _ = eval_logger_source()
    origin = FROM_VERSIONS
    if _has_hash_column(table, run):
        try:
            events += _hash_events(
                configs, start, end, run, table, events, settings_since
            )
            origin = FROM_EVALS
        except Exception as exc:
            if not is_clickhouse_api_read_unavailable_error(exc):
                raise
    if len(events) > lanes.MAX_NEW_KEYS:
        raise lanes.TooManyKeys(f"{len(events)} eval changes")
    return origin, events
