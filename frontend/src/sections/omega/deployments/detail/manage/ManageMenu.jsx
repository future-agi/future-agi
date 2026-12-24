import React, { useState } from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";
import IconButton from "@mui/material/IconButton";
import ListItemIcon from "@mui/material/ListItemIcon";
import ListItemText from "@mui/material/ListItemText";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";

import { useCanManageDeployments } from "src/sections/omega/code/manageRole";

import DeployIcon from "../../components/DeployIcon";
import { manageActions } from "./manageActions";
import ManageDialog from "./ManageDialog";

const quiet = (event) => event.stopPropagation();

/**
 * Pause, restart, new access token and delete for one deployment: "More" on
 * its page, three dots on its row in the list. Nothing for a member, whom EE
 * refuses all of them. An action that cannot be used now stays listed with the
 * reason under it. The dialog of an action opens here, or with `onChoose`
 * wherever the caller keeps it.
 */
export default function ManageMenu({
  deployment,
  compact = false,
  onChoose,
  onDeleted,
}) {
  const canManage = useCanManageDeployments();
  const [anchor, setAnchor] = useState(null);
  const [kind, setKind] = useState(null);
  if (!canManage) return null;
  const opener = {
    "aria-haspopup": "menu",
    "aria-expanded": Boolean(anchor),
    "data-testid": "manage-menu",
    onClick: (event) => {
      event.stopPropagation();
      setAnchor(event.currentTarget);
    },
    onKeyDown: quiet,
  };
  return (
    // A row of the list opens the deployment on a click; none of these do.
    <span onClick={quiet} onKeyDown={quiet}>
      {compact ? (
        <IconButton
          {...opener}
          size="small"
          aria-label={`More actions for ${deployment.name}`}
          sx={{ color: "text.primary" }}
        >
          <DeployIcon name="more" size={18} />
        </IconButton>
      ) : (
        <Button
          {...opener}
          size="small"
          variant="outlined"
          color="inherit"
          endIcon={<DeployIcon name="chevronDown" size={14} />}
        >
          More
        </Button>
      )}
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        MenuListProps={{ "aria-label": `Actions for ${deployment.name}` }}
      >
        {manageActions(deployment).map((action) => (
          <MenuItem
            key={action.kind}
            disabled={Boolean(action.reason)}
            onClick={() => {
              setAnchor(null);
              if (onChoose) onChoose(action.kind);
              else setKind(action.kind);
            }}
            data-testid={`manage-${action.kind}`}
          >
            <ListItemIcon
              sx={{ color: action.danger ? "error.main" : "inherit" }}
            >
              <DeployIcon name={action.icon} size={16} />
            </ListItemIcon>
            <ListItemText
              primary={action.label}
              secondary={action.reason || null}
              primaryTypographyProps={{
                typography: "s1",
                color: action.danger ? "error.main" : undefined,
              }}
              secondaryTypographyProps={{ typography: "s3" }}
            />
          </MenuItem>
        ))}
      </Menu>
      <ManageDialog
        kind={kind}
        deployment={deployment}
        onClose={() => setKind(null)}
        onDeleted={onDeleted}
      />
    </span>
  );
}

ManageMenu.propTypes = {
  deployment: PropTypes.object.isRequired,
  /** Three dots instead of a "More" button, for a row. */
  compact: PropTypes.bool,
  /**
   * Told which action was chosen, to show its dialog outside this menu: a row
   * leaves a filtered list as soon as its deployment changes.
   */
  onChoose: PropTypes.func,
  onDeleted: PropTypes.func,
};
