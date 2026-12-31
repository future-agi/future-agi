"""Refuse composite child weights that cannot weigh a composite's children.

A weight map is ``{"<child_template_id>": <weight>}``. It is stated on the
composite itself (``child_weights``) or on one of its bindings
(``composite_weight_overrides``, on the entry or inside its config). A child the
map leaves out keeps its own weight, so a map may set some children to 0 as long
as one child still counts.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

from model_hub.models.evals_metric import CompositeEvalChild

WEIGHTS_KEY = "composite_weight_overrides"


def weight_number(child_id: Any, weight: Any) -> float:
    """``weight`` as a number, or ValueError when it cannot be a weight."""
    number = math.nan
    # float(True) is 1.0, so a boolean is refused before the conversion.
    if not isinstance(weight, bool):
        try:
            number = float(weight)
        except (TypeError, ValueError, OverflowError):
            pass
    if not math.isfinite(number):
        raise ValueError(f"Weight for {child_id!r} must be a number.")
    if number < 0:
        raise ValueError(f"Weight for {child_id!r} must not be negative.")
    return number


def _numbers(weights: Any) -> dict[str, float]:
    if not isinstance(weights, Mapping):
        raise ValueError(
            f"{WEIGHTS_KEY} must be an object mapping child_template_id to weight."
        )
    return {str(key): weight_number(key, value) for key, value in weights.items()}


def check_child_weights(
    weights: Any,
    children: Mapping[str, float],
    *,
    also_known: Iterable[str] = (),
) -> None:
    """Raise ValueError unless ``weights`` can weigh ``children``.

    ``children`` maps every child id to the weight it has when ``weights``
    leaves it out. Ids in ``also_known`` are let through and weigh nothing.
    None and an empty map state no weights.
    """
    if weights is None:
        return
    numbers = _numbers(weights)
    if not numbers:
        return
    unknown = sorted(set(numbers) - set(children) - set(also_known))
    if unknown:
        raise ValueError(
            "Weights name evaluations that are not children of this composite: "
            f"{', '.join(unknown)}."
        )
    if sum(numbers.get(child, weight) for child, weight in children.items()) <= 0:
        raise ValueError("At least one child weight must be greater than 0.")


def _stated_weights(weights: Any, config: Any) -> Iterator[Any]:
    """Every weight map a binding states: its own field, then in its config."""
    if weights is not None:
        yield weights
    if not isinstance(config, Mapping):
        return
    for holder in (config, config.get("config"), config.get("run_config")):
        if isinstance(holder, Mapping) and holder.get(WEIGHTS_KEY) is not None:
            yield holder[WEIGHTS_KEY]


def _runs_jury(template: Any, version: Any) -> bool:
    snapshot = getattr(version, "config_snapshot", None)
    return bool(
        (template.config or {}).get("jury")
        or (isinstance(snapshot, Mapping) and snapshot.get("jury"))
    )


def check_binding_weights(
    entry: Mapping[str, Any],
    template: Any,
    *,
    version: Any = None,
    metric: Any = None,
) -> None:
    """Raise ValueError on weights in ``entry`` that ``template`` cannot use.

    Only a composite reads weights, so any other template passes. ``metric`` is
    the stored binding on an edit: the edit form sends back every weight stored
    on it, also those of children removed from the composite since, so these
    ids stay accepted. A jury may run the children saved with its version and
    not the current ones, so only its numbers are checked.
    """
    if getattr(template, "template_type", None) != "composite":
        return
    stated = list(_stated_weights(entry.get(WEIGHTS_KEY), entry.get("config")))
    if not stated:
        return
    if metric is not None and str(metric.template_id) != str(template.id):
        metric = None  # The edit moves the binding to another template.
    if version is None and metric is not None:
        version = metric.pinned_version
    if _runs_jury(template, version):
        for weights in stated:
            _numbers(weights)
        return
    children = {
        str(child_id): weight
        for child_id, weight in CompositeEvalChild.no_workspace_objects.filter(
            parent=template, deleted=False
        ).values_list("child_id", "weight")
    }
    stored: set[str] = set()
    if metric is not None:
        for weights in _stated_weights(
            metric.composite_weight_overrides, metric.config
        ):
            if isinstance(weights, Mapping):
                stored.update(str(key) for key in weights)
    for weights in stated:
        check_child_weights(weights, children, also_known=stored)
