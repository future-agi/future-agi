"""Resolve explicit dataset binding selections before any persistent change."""

from uuid import UUID

from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion


def selected_dataset_eval_version(
    template: EvalTemplate, selection: object
) -> EvalTemplateVersion | None:
    """A scoped template's live version, or None for its moving default."""
    if selection is None or (isinstance(selection, str) and not selection.strip()):
        return None
    versions = EvalTemplateVersion.objects.filter(eval_template=template, deleted=False)
    if selection == "latest":
        version = versions.order_by("-version_number").first()
    else:
        try:
            version_id = UUID(str(selection))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValueError("Selected version must be a UUID or latest") from exc
        version = versions.filter(id=version_id).first()
    if version is None:
        raise ValueError("Selected version not found")
    # A version is only valid for the template binding's tenant.  Historical
    # system versions may have NULL tenant fields, so those remain visible;
    # explicitly scoped versions must agree with the template on both axes.
    if (
        version.organization_id is not None
        and version.organization_id != template.organization_id
    ) or (
        version.workspace_id is not None
        and version.workspace_id != template.workspace_id
    ):
        raise ValueError("Selected version not found")
    return version
