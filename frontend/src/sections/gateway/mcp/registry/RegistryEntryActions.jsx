import React, { useState } from "react";
import PropTypes from "prop-types";
import IconButton from "@mui/material/IconButton";
import ListItemIcon from "@mui/material/ListItemIcon";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

import Iconify from "src/components/iconify";

import GatewayAdminOnly from "../../components/GatewayAdminOnly";
import { cardMenuAnchor } from "../../components/StackedRowCards";
import { offersUse, readOnlyReason, serverActionReason } from "./registryEntry";

// A row's menu: Use this server on an approved entry, then Edit and Remove.
// Every row has it. For a member, or on an entry mirrored from the official
// registry, Edit and Remove stay in the menu disabled, with the reason on a
// line above them. A disabled Use this server says why on hover and to
// assistive tech, from a wrapper: a disabled menu item fires no events.
export default function RegistryEntryActions({ entry, context }) {
  const [anchor, setAnchor] = useState(null);
  const reason = readOnlyReason(entry, context.canEdit);
  const serverReason = serverActionReason(entry, context.canEdit);
  const close = () => setAnchor(null);
  const run = (action) => () => {
    close();
    if (!reason) action(entry);
  };
  const serverItem = (
    <MenuItem
      disabled={Boolean(serverReason)}
      onClick={() => {
        close();
        if (!serverReason) context.onUse(entry);
      }}
    >
      <ListItemIcon>
        <Iconify icon="solar:server-square-linear" width={16} />
      </ListItemIcon>
      Use this server
    </MenuItem>
  );
  let serverAction = null;
  if (offersUse(entry)) {
    if (!context.canEdit) {
      serverAction = (
        <GatewayAdminOnly allowed={false} display="block">
          {serverItem}
        </GatewayAdminOnly>
      );
    } else if (serverReason) {
      serverAction = (
        <Tooltip title={serverReason}>
          <span style={{ display: "block" }}>{serverItem}</span>
        </Tooltip>
      );
    } else {
      serverAction = serverItem;
    }
  }
  return (
    <>
      <IconButton
        size="small"
        aria-label={`Actions for ${entry.name}`}
        aria-haspopup="menu"
        onClick={(event) => {
          event.stopPropagation();
          setAnchor(event.currentTarget);
        }}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      <Menu
        anchorEl={cardMenuAnchor(anchor)}
        open={Boolean(anchor)}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        disableScrollLock
      >
        {serverAction}
        {reason && (
          <Typography
            component="li"
            role="none"
            typography="s3"
            color="text.secondary"
            sx={{ px: 2, py: 0.75, maxWidth: 260 }}
          >
            {reason}
          </Typography>
        )}
        <MenuItem disabled={Boolean(reason)} onClick={run(context.onEdit)}>
          <ListItemIcon>
            <Iconify icon="solar:pen-linear" width={16} />
          </ListItemIcon>
          Edit
        </MenuItem>
        <MenuItem disabled={Boolean(reason)} onClick={run(context.onRemove)}>
          <ListItemIcon>
            <Iconify icon="solar:trash-bin-minimalistic-linear" width={16} />
          </ListItemIcon>
          Remove
        </MenuItem>
      </Menu>
    </>
  );
}

RegistryEntryActions.propTypes = {
  entry: PropTypes.object.isRequired,
  context: PropTypes.shape({
    canEdit: PropTypes.bool,
    onEdit: PropTypes.func.isRequired,
    onRemove: PropTypes.func.isRequired,
    onUse: PropTypes.func.isRequired,
  }).isRequired,
};
