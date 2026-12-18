"""Hooks other apps register with the gateway's control-plane endpoints.

``agentcc`` does not import the apps built on it. An app that issues gateway keys of its
own, or owns some of the request logs the gateway delivers, registers here from its
``AppConfig.ready``:

- a key source adds keys to the gateway's bulk key pull;
- a log claimer takes the log entries it owns out of a webhook batch before ordinary
  ingestion, and returns the rest with the number it handled.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

import structlog

logger = structlog.get_logger(__name__)

KeySource = Callable[[], Iterable[dict]]
LogClaimer = Callable[[list], tuple[list, int]]

_key_sources: dict[str, KeySource] = {}
_log_claimers: dict[str, LogClaimer] = {}


def register_key_source(name: str, source: KeySource) -> None:
    """Add ``source``'s keys to every bulk key pull (registering a name again replaces it)."""
    _key_sources[name] = source


def register_log_claimer(name: str, claimer: LogClaimer) -> None:
    """Let ``claimer`` take its own entries out of each webhook log batch."""
    _log_claimers[name] = claimer


def extra_gateway_keys() -> tuple[list[dict], bool]:
    """Every registered source's keys, and whether every source answered.

    A failing source is left out on its own, so it cannot take ordinary customer keys down
    with it (for example, its table not existing yet while migrations are pending). The
    caller must then not mark the pull complete: the gateway keeps the keys it holds from
    that source instead of dropping them.
    """
    keys: list[dict] = []
    complete = True
    for name, source in _key_sources.items():
        try:
            keys.extend(source())
        except Exception:  # noqa: BLE001 - one source must not fail the whole pull
            logger.exception("gateway_key_source_failed", source=name)
            complete = False
    return keys, complete


def claim_logs(logs: list) -> tuple[list, int]:
    """Pass the batch through every registered claimer.

    A claimer's error propagates: the webhook then refuses the batch, so the gateway keeps
    the evidence and re-sends it rather than losing what the claimer owns.
    """
    handled = 0
    for claimer in _log_claimers.values():
        logs, count = claimer(logs)
        handled += count
    return logs, handled
