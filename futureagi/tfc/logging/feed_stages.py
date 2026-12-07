"""Request-local timings for the issues list. No scope mutations or child spans."""

import os
from time import monotonic_ns

ROUTE = "/tracer/feed/issues/"
PREFIX = "feed_issues."
PHASES = ("admit", "pg_select", "member_enrich", "latest", "build_rows", "response")
FULL = tuple(PREFIX + phase + "_ms" for phase in PHASES)
EMPTY = (FULL[0], FULL[1], FULL[-1])
COUNT = PREFIX + "entered_n"
OUTCOME = PREFIX + "outcome"
PAGE = PREFIX + "page_bin"
MEMBERS = PREFIX + "member_bin"
_LIMITS = {**dict.fromkeys(FULL, 600_000), COUNT: 6, PAGE: 3, MEMBERS: 5}
_PATHS = {
    "ok": (FULL,),
    "empty_scope": (EMPTY,),
    "empty_page": (EMPTY,),
    "not_admitted": (FULL[:1],),
    **dict.fromkeys(
        ("error", "aborted"),
        tuple(path[:n] for path in (FULL, EMPTY) for n in range(1, len(path) + 1)),
    ),
}


def active_client():
    if os.environ.get("SENTRY_FEED_ISSUES_STAGE_TIMING") != "true":
        return None
    try:
        import sentry_sdk

        from tfc.deployment_telemetry.config import telemetry_is_disabled
        from tfc.logging import sentry

        if (
            telemetry_is_disabled()
            or not sentry.SENTRY_ENABLED
            or not sentry.SENTRY_DSN
        ):
            return None
        client = sentry_sdk.get_client()
        if (
            sentry._feed_django_client_ref is not None
            and client is sentry._feed_django_client_ref()
            and client.is_active()
            and client.transport is not None
        ):
            return client
    except Exception:  # noqa: BLE001, S110
        # Fail open for business, closed for fields; no recursive Sentry/log sink.
        pass  # Fall back to ordinary sampling/scrubbing if the SDK is unavailable.
    return None


def route_source(value):
    from sentry_sdk.tracing import TransactionSource

    return value is TransactionSource.ROUTE or (type(value) is str and value == "route")


def exact(value, literal):
    return type(value) is str and value == literal


def forced_request(context):
    environ = context.get("wsgi_environ")
    txn = context.get("transaction_context")
    return (
        type(environ) is dict
        and type(txn) is dict
        and exact(txn.get("op"), "http.server")
        and exact(environ.get("REQUEST_METHOD"), "GET")
        and exact(environ.get("PATH_INFO"), ROUTE)
        and active_client() is not None
    )


def project_tuple(data) -> dict[str, int | str]:
    """Project a whole tuple or nothing; never coerce or render an SDK value."""
    if type(data) is not dict or len(data) > 128:
        return {}
    for key in data:
        if type(key) is not str or (
            key.startswith(PREFIX) and key != OUTCOME and key not in _LIMITS
        ):
            return {}
    outcome = data.get(OUTCOME)
    if type(outcome) is not str or len(outcome) > 12 or outcome not in _PATHS:
        return {}
    selected: dict[str, int | str] = {}
    for name, maximum in _LIMITS.items():
        if name in data:
            value = data[name]
            if type(value) is not int or not 0 <= value <= maximum:
                return {}
            selected[name] = value
    phases = tuple(key for key in FULL if key in selected)
    if phases not in _PATHS[outcome] or selected.get(COUNT) != len(phases):
        return {}
    if MEMBERS in selected and FULL[2] not in phases:
        return {}
    if PAGE in selected:
        if FULL[1] not in phases:
            return {}
        if (FULL[2] in phases and selected[PAGE] == 0) or (
            phases == EMPTY and selected[PAGE] != 0
        ):
            return {}
    selected[OUTCOME] = outcome
    return selected


def _current_root():
    import sentry_sdk

    root = sentry_sdk.get_current_scope().transaction
    if (
        root is not None
        and root.timestamp is None
        and root.sampled is True
        and exact(root.op, "http.server")
        and exact(root.name, ROUTE)
        and route_source(root.source)
    ):
        return root
    return None


class FeedStages:
    def __init__(self, client, root):
        self.client = client
        self.root = root
        self.values = {}
        self.entered = []
        self.phase = None
        self.last_ns = None
        self.invalid = False
        self.outcome = "not_admitted"
        self.move("admit")

    @classmethod
    def begin(cls, request):
        try:
            client = active_client()
            if (
                client is not None
                and exact(request.method, "GET")
                and exact(request.path_info, ROUTE)
            ):
                root = _current_root()
                if root is not None:
                    return cls(client, root)
        except Exception:  # noqa: BLE001, S110
            # Fail open for business, closed for fields; no recursive Sentry/log sink.
            pass  # Instrumentation is optional even on SDK/clock failure.
        return None

    def move(self, phase=None):
        """End the active interval; optionally start its successor at the same instant."""
        if self.invalid or (phase is None and self.phase is None):
            return
        try:
            if phase is not None:
                self.entered.append(PREFIX + phase + "_ms")
                if tuple(self.entered) not in _PATHS["error"]:
                    self.invalid = True
                    return
            now = monotonic_ns()
            if type(now) is not int or (
                self.last_ns is not None and now < self.last_ns
            ):
                self.invalid = True
                return
            if self.phase is not None:
                # Non-None phase implies last_ns from the same successful transition.
                self.values[PREFIX + self.phase + "_ms"] = (
                    now - self.last_ns  # type: ignore[operator]
                ) // 1_000_000
            self.phase, self.last_ns = phase, now
        except Exception:  # noqa: BLE001
            # Fail open for business, closed for fields; no recursive Sentry/log sink.
            self.invalid = True

    def page_selected(self, size):
        # Empty / 1–10 / 11–25 / larger page. Only called after list().
        self.values[PAGE] = sum(size > bound for bound in (0, 10, 25))

    def members_selected(self, size):
        # Empty / 1–10 / 11–100 / 101–1000 / 1001–10000 / larger batch.
        self.values[MEMBERS] = sum(size > bound for bound in (0, 10, 100, 1000, 10000))

    def finish(self, response=None, exc=None):
        self.move()
        if (
            self.invalid
            or active_client() is not self.client
            or _current_root() is not self.root
        ):
            return
        outcome = self.outcome
        if exc is not None:
            outcome = "error" if isinstance(exc, Exception) else "aborted"
        elif response.status_code >= 500 or (
            response.status_code >= 400 and outcome != "not_admitted"
        ):
            outcome = "error"
        values = project_tuple(
            {**self.values, COUNT: len(self.entered), OUTCOME: outcome}
        )
        if values:
            for key, value in values.items():
                if key != OUTCOME:
                    self.root.set_data(key, value)
            self.root.set_data(OUTCOME, outcome)
