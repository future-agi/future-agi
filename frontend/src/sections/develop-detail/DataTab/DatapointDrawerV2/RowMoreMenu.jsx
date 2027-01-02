import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Divider,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { PanelIconButton } from "src/sections/common/RowPanel/RowPanelShell";
import { keyLabel } from "src/utils/keymap";
import { isSurfaceShown } from "src/launch/launchSwitch";

const VIEW_ONLY = "You have view access";

/**
 * The Row view header's ⋯ menu (PRODUCT-SPEC §3.4): Open source trace ·
 * Add to annotation queue… · New experiment on this row… · Duplicate row ·
 * Copy to dataset… · Download row (JSON) · Delete row. As of an older
 * version (integration) the host passes read items only: Open source trace ·
 * Copy row as JSON · Download row (JSON) · Open version history.
 * `items` = {key: {onClick, disabled, hint}}.
 */
const RowMoreMenu = ({ items, canEdit }) => {
  const [anchor, setAnchor] = useState(null);
  const close = () => setAnchor(null);
  const run = (fn, el) => () => {
    close();
    fn?.(el);
  };
  const entry = (key, label, icon, opts = {}) => {
    const item = items[key];
    if (!item) return null;
    const blocked = opts.write && !canEdit;
    // Viewers get no Delete at all (PRODUCT-SPEC §3.4 States).
    if (opts.danger && !canEdit) return null;
    return (
      <MenuItem
        key={key}
        dense
        disabled={blocked || item.disabled}
        onClick={run(item.onClick, anchor)}
      >
        <ListItemIcon>
          <Iconify icon={icon} width={16} />
        </ListItemIcon>
        <ListItemText
          primary={label}
          secondary={blocked ? VIEW_ONLY : item.hint}
          primaryTypographyProps={{ typography: "s1" }}
          secondaryTypographyProps={{ typography: "s3" }}
        />
        {opts.key && (
          <Typography
            component="span"
            typography="s2"
            color="text.disabled"
            sx={{ flex: "0 0 auto", ml: 2 }}
          >
            {keyLabel(opts.key)}
          </Typography>
        )}
      </MenuItem>
    );
  };
  return (
    <>
      <PanelIconButton
        title="More actions"
        icon="solar:menu-dots-linear"
        onClick={(e) => setAnchor(e.currentTarget)}
        active={Boolean(anchor)}
      />
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ paper: { sx: { minWidth: 260 } } }}
      >
        {[
          entry(
            "openTrace",
            "Open source trace",
            "solar:routing-2-linear",
          ),
          // integration (DM-07): an expired source opens its kept copy instead.
          entry("openSaved", "Open saved copy", "solar:history-linear"),
          entry(
            "addToQueue",
            "Add to annotation queue…",
            "solar:inbox-in-linear",
            {
              key: "addToQueue",
              write: true,
            },
          ),
          entry(
            "newExperiment",
            "New experiment on this row…",
            "solar:test-tube-linear",
            {
              write: true,
            },
          ),
          entry("duplicate", "Duplicate row", "solar:documents-linear", {
            write: true,
          }),
          entry("copyTo", "Copy to dataset…", "solar:export-linear", {
            write: true,
          }),
          // integration: the as-of menu's read items (only when given).
          entry("copyJson", "Copy row as JSON", "solar:copy-linear"),
          entry("download", "Download row (JSON)", "solar:download-linear"),
          isSurfaceShown("dataset.versions") &&
            entry("history", "Open version history", "solar:history-linear"),
          items.delete && canEdit ? <Divider key="d" /> : null,
          entry("delete", "Delete row", "solar:trash-bin-trash-linear", {
            write: true,
            danger: true,
          }),
        ]}
      </Menu>
    </>
  );
};

RowMoreMenu.propTypes = {
  items: PropTypes.object.isRequired,
  canEdit: PropTypes.bool,
};

export default RowMoreMenu;
