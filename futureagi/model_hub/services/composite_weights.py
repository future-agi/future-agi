"""Per-binding child weights of a composite evaluation in an experiment.

The composite runner scores on ``UserEvalMetric.composite_weight_overrides``
(``{"<child_template_id>": <weight>}``). Callers state the weights in one of
two ways: the API and the Manage evaluations drawer send them on the entry, the
experiment wizard sends them inside the entry's ``config``, which is also where
it reads them back from. Both are read here, and stored in both places, so the
run, the wizard and the run's settings hash all hold the same weights.
"""

from __future__ import annotations

import math

import structlog

logger = structlog.get_logger(__name__)

WEIGHTS_KEY = "composite_weight_overrides"
# Objects inside an entry's config that may hold the weights, after config itself.
_NESTED = ("config", "run_config")

# The entry names no weights (null counts as naming none; {} clears them).
WEIGHTS_UNSET = object()


def _is_composite(template):
    return getattr(template, "template_type", None) == "composite"


def _clean(value):
    if not isinstance(value, dict):
        raise ValueError(
            f"{WEIGHTS_KEY} must be an object mapping child_template_id to weight."
        )
    cleaned = {}
    for child_id, weight in value.items():
        number = weight
        if isinstance(weight, str):
            try:
                number = float(weight)
            except ValueError:
                number = None
        if (
            isinstance(number, bool)
            or not isinstance(number, int | float)
            or not math.isfinite(number)
        ):
            raise ValueError(f"Weight for {child_id!r} must be a number.")
        cleaned[str(child_id)] = number
    return cleaned or None


def _config_weights(config):
    if not isinstance(config, dict):
        return None
    for holder in (config, *(config.get(name) for name in _NESTED)):
        if isinstance(holder, dict) and holder.get(WEIGHTS_KEY) is not None:
            return holder[WEIGHTS_KEY]
    return None


def entry_weight_overrides(entry, template):
    """The weights an eval entry states for ``template``.

    The entry's own field wins over its config. Returns ``None`` when the entry
    clears them, ``WEIGHTS_UNSET`` when it names none or the template is not a
    composite. Raises ``ValueError`` on weights that are not numbers.
    """
    if not _is_composite(template):
        return WEIGHTS_UNSET
    stated = entry.get(WEIGHTS_KEY)
    if stated is None:
        stated = _config_weights(entry.get("config"))
    return WEIGHTS_UNSET if stated is None else _clean(stated)


def edited_weight_overrides(entry, template, metric):
    """The weights ``metric`` holds after an edit by ``entry``.

    An entry that names none keeps the stored ones on the same template and
    drops them on a template move, as an omitted version pin does.
    """
    weights = entry_weight_overrides(entry, template)
    if weights is not WEIGHTS_UNSET or not _is_composite(template):
        return weights
    if str(metric.template_id) != str(entry["template_id"]):
        return None
    return metric_weight_overrides(metric)


def with_weight_overrides(config, weights):
    """``config`` naming exactly ``weights``; unchanged for ``WEIGHTS_UNSET``."""
    if weights is WEIGHTS_UNSET:
        return config
    updated = {k: v for k, v in (config or {}).items() if k != WEIGHTS_KEY}
    for name in _NESTED:
        nested = updated.get(name)
        if isinstance(nested, dict) and WEIGHTS_KEY in nested:
            updated[name] = {k: v for k, v in nested.items() if k != WEIGHTS_KEY}
    if weights:
        updated[WEIGHTS_KEY] = weights
    return updated


def store_weight_overrides(metric, weights):
    """Set ``weights`` on ``metric`` and in its config, so neither goes stale."""
    if weights is WEIGHTS_UNSET:
        return
    metric.composite_weight_overrides = weights
    metric.config = with_weight_overrides(metric.config, weights)


def metric_weight_overrides(metric):
    """The weights an experiment's stored evaluation scores with, or ``None``.

    Evaluations the wizard saved before their weights were stored on the metric
    hold them in ``config`` only, so that is read when the metric names none.
    """
    if not _is_composite(metric.template):
        return None
    stored = metric.composite_weight_overrides
    if stored is None:
        stored = _config_weights(metric.config)
        if stored is None:
            return None
    try:
        return _clean(stored)
    except ValueError:
        logger.warning("composite_weights_unreadable", metric_id=str(metric.id))
        return None
