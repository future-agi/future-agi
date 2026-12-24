"""The worker side of the Insights demo seed's span writer
(``_insights_demo_spans.Every``), which builds and writes every unit's rows
in several fresh (spawned) processes at once.

A fresh process loads this module before Django is set up, to find its
initializer, so the module imports nothing of Django or the app when it
loads: ``ready`` sets Django up, and only then does ``write_units`` load the
seed's modules and run a job. A setup that fails is raised by the worker's
first job, so the seed stops with it rather than the pool starting workers
again and again.
"""

_FAILED: list[Exception] = []


def ready() -> None:
    """Sets Django up in a fresh worker process."""
    try:
        import django

        django.setup()
    except Exception as exc:  # noqa: BLE001 - raised by the first job instead
        _FAILED.append(exc)


def write_units(args) -> dict:
    """Runs one job (``_insights_demo_spans._write_units``)."""
    if _FAILED:
        raise RuntimeError(f"The worker could not set Django up: {_FAILED[0]!r}")
    from tracer.management.commands import _insights_demo_spans as spans

    return spans._write_units(args)
