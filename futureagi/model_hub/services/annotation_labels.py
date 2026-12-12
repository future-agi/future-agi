"""Creating an annotation label: one path for the app and the public route.

The serializer carries the name, type and project rules and the model's own
``full_clean`` carries the type settings rules; this module only turns a
failure of either into one message for the caller.
"""

from django.core.exceptions import ValidationError
from rest_framework import serializers

from accounts.utils import get_request_organization
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.utils.workspace_scope import request_workspace_filter


class LabelRefused(Exception):
    """The label was not created; ``str(exc)`` is the message for the caller."""


def save_new_label(serializer, organization):
    """Save the validated ``serializer`` as a label of ``organization``.

    Raises :class:`LabelRefused` when the serializer or the model refuses it.
    """
    try:
        return serializer.save(organization=organization)
    except serializers.ValidationError as exc:
        # Serializer or model raised duplicate-label validation.
        raise LabelRefused(f"Annotation label creation failed: {exc.detail}") from exc
    except ValidationError as exc:
        # ``AnnotationsLabels.save()`` calls ``full_clean()``, which raises
        # Django's ValidationError on bad settings (e.g. numeric min >= max).
        detail = exc.message_dict if hasattr(exc, "message_dict") else exc.messages
        raise LabelRefused(f"Annotation label creation failed: {detail}") from exc


def labels_for_request(request):
    """The live labels the caller's organization and workspace can see."""
    return AnnotationsLabels.no_workspace_objects.filter(
        organization=get_request_organization(request),
        deleted=False,
    ).filter(request_workspace_filter(request))
