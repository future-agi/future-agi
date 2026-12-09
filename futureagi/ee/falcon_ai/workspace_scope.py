def scoped_workspace(context):
    """Return the workspace only when it belongs to the current organization."""
    organization = getattr(context, "organization", None)
    workspace = getattr(context, "workspace", None)
    if organization and workspace and workspace.organization_id == organization.pk:
        return workspace
    return None
