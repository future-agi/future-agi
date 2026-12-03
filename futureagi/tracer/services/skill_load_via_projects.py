"""Project placement for the B7 skill-load via denylist (SKILLS_LOAD_VIA_DENYLIST).

The kill switch must deny a source wherever its loads are read. So it places
every requested project in its workspace, soft-deleted and simulation projects
included, and the lookup uses the unfiltered manager. It reads only project
rows (id, workspace, organization), never span data.
"""

from typing import Any


def project_workspace_rows(identifiers) -> list[tuple[Any, Any, Any]]:
    """(project id, workspace id or None, organization id) for each existing id."""
    from tracer.models.project import Project

    # workspace_id is nullable: a project may have no workspace of its own.
    return list(
        Project.with_simulation.filter(id__in=identifiers).values_list(
            "id", "workspace_id", "organization_id"
        )
    )
