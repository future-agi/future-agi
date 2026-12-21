"""Content identity of a pinned evaluator version and of the evaluator list.

``EvalTemplateVersion`` calls itself immutable but nothing enforces it
(model_hub/models/evals_metric.py: the docstring says "Immutable version
snapshot", ``save()`` does not guard, and setting a default only flips
``is_default``). So a pin is the version's CONTENT hash: every concrete field
except an explicit exclusion list. ``HASHED_FIELDS`` pins today's scoring set;
a test fails when a new field is in neither list.
"""

import hashlib
import json
from datetime import date, datetime
from uuid import UUID

from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

# Identity, timestamps and display-only fields: they do not change what scores.
EXCLUDED_FIELDS = frozenset(
    {
        "id",
        "created_at",
        "updated_at",
        "deleted",
        "deleted_at",
        "is_default",
        "created_by",
        "organization",
        "workspace",
        "eval_tags",
        # Test panel inputs saved with the version; display state only.
        "test_mapping",
    }
)
HASHED_FIELDS = frozenset(
    {
        "eval_template",
        "version_number",
        "prompt_messages",
        "config_snapshot",
        "criteria",
        "model",
        "output_type_normalized",
        "pass_threshold",
        "choice_scores",
        "error_localizer_enabled",
    }
)

# The evaluation runner also reads the LIVE template (its config carries the
# evaluator type id and, for a code evaluator, the code itself), so the pin
# covers the template too. Scope, identity, timestamps and display-only or
# permission fields do not change what scores.
TEMPLATE_EXCLUDED_FIELDS = frozenset(
    {
        "id",
        "created_at",
        "updated_at",
        "deleted",
        "deleted_at",
        "organization",
        "workspace",
        "description",
        "eval_tags",
        "visible_ui",
        "allow_edit",
        "allow_copy",
    }
)
TEMPLATE_HASHED_FIELDS = frozenset(
    {
        "name",
        "owner",
        "config",
        "eval_id",
        "criteria",
        "choices",
        "multi_choice",
        "model",
        "proxy_agi",
        "evaluator_id",
        "template_type",
        "eval_type",
        "output_type_normalized",
        "pass_threshold",
        "choice_scores",
        "error_localizer_enabled",
        "aggregation_enabled",
        "aggregation_function",
        "composite_child_axis",
    }
)


def hashed_field_names():
    """Every concrete field of the version that is not excluded."""
    return sorted(
        field.name
        for field in EvalTemplateVersion._meta.concrete_fields
        if field.name not in EXCLUDED_FIELDS
    )


def _plain(value):
    if isinstance(value, (UUID, datetime, date)):
        return str(value)
    return value


def canonical_json(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=_plain
    )


def sha256_of(value):
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def version_content_hash(version):
    content = {
        name: _plain(getattr(version, field.attname))  # type: ignore[union-attr]
        for name in hashed_field_names()
        for field in [EvalTemplateVersion._meta.get_field(name)]
    }
    return sha256_of(content)


def template_hashed_field_names():
    """Every concrete field of the template that is not excluded."""
    return sorted(
        field.name
        for field in EvalTemplate._meta.concrete_fields
        if field.name not in TEMPLATE_EXCLUDED_FIELDS
    )


def template_content_hash(template):
    content = {
        name: _plain(getattr(template, field.attname))  # type: ignore[union-attr]
        for name in template_hashed_field_names()
        for field in [EvalTemplate._meta.get_field(name)]
    }
    return sha256_of(content)


def evaluator_digest(pinned):
    """sha256 of the canonical evaluator list sorted by (templateId, version).

    Each entry is ``{templateId, version, contentHash, templateHash}``.
    """
    entries = sorted(
        (
            {
                "templateId": str(item["templateId"]),
                "version": item["version"],
                "contentHash": item["contentHash"],
                "templateHash": item["templateHash"],
            }
            for item in pinned
        ),
        key=lambda item: (item["templateId"], item["version"]),
    )
    return sha256_of(entries)
