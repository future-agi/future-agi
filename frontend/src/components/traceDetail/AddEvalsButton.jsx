import React from "react";
import PropTypes from "prop-types";
import { Button } from "@mui/material";
import { useNavigate } from "react-router";
import Iconify from "src/components/iconify";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useObserveProjects } from "src/sections/tasks/hooks/useObserveProjects";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { addEvalsHrefFor } from "./addEvalsHref";

/**
 * Opens the task creator on this span, where evaluations of a trace are added.
 * Shown only when that page works for the viewer and the trace: a role that may
 * create tasks, and a project the page's Project field offers (Observe projects
 * of this workspace; the drawer also opens traces of other kinds of projects).
 */
export default function AddEvalsButton({ projectId, span }) {
  const navigate = useNavigate();
  const { role } = useSafeAuthContext();
  const canAdd =
    RolePermission.OBSERVABILITY[PERMISSIONS.ADD_TASKS_ALERTS][role] === true &&
    Boolean(projectId && span?.id);
  const { projectsList } = useObserveProjects({ enabled: canAdd });
  if (!canAdd || !projectsList?.some((project) => project.id === projectId))
    return null;

  return (
    <Button
      size="small"
      variant="outlined"
      startIcon={<Iconify icon="solar:add-circle-linear" width={13} />}
      // The address holds the id of a draft it saves, so make it on the click.
      onClick={() =>
        navigate(
          addEvalsHrefFor({
            projectId,
            span,
            returnTo: `${window.location.pathname}${window.location.search}`,
          }),
        )
      }
      sx={{ flexShrink: 0 }}
    >
      Add Evals
    </Button>
  );
}

AddEvalsButton.propTypes = {
  projectId: PropTypes.string,
  span: PropTypes.shape({ id: PropTypes.string }),
};
