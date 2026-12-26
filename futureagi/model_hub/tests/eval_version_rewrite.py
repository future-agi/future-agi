"""Test-setup escape hatch for the saved-version immutability guard.

Where the guard is installed, a saved EvalTemplateVersion refuses content
changes. Some tests need a version row in a state the product never produces
(a legacy snapshot, a foreign template, a changed model) and rewrite it
directly; wrap that statement in ``allow_content_rewrites()``. Product code
never does this.
"""

from contextlib import contextmanager
from unittest import mock

from model_hub.models import evals_metric


@contextmanager
def allow_content_rewrites():
    if not hasattr(evals_metric, "EVAL_VERSION_MUTABLE_FIELDS"):
        # No immutability guard on this branch: rewrites already go through.
        yield
        return
    fields = evals_metric.EvalTemplateVersion._meta.concrete_fields
    everything = frozenset(
        name for field in fields for name in (field.name, field.attname)
    )
    with mock.patch.object(evals_metric, "EVAL_VERSION_MUTABLE_FIELDS", everything):
        yield
