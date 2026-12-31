import React, { useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  ButtonBase,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Tooltip,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { viewerCant } from "src/utils/rolePermissionMapping";

export const VOICE_ACTIONS = [
  {
    id: "annotate",
    label: "Annotate",
    icon: "solar:chat-round-line-linear",
    write: true,
  },
  {
    id: "queue",
    label: "Add to annotation queue",
    icon: "solar:list-plus-linear",
    write: true,
  },
  {
    id: "dataset",
    label: "Move to dataset",
    icon: "solar:database-linear",
    write: true,
  },
  { id: "tags", label: "Add tags", icon: "solar:tag-linear", write: true },
  {
    id: "download",
    label: "Download raw data",
    icon: "solar:download-minimalistic-linear",
  },
];

export const VOICE_WRITE_ACTION_IDS = new Set(
  VOICE_ACTIONS.filter((a) => a.write).map((a) => a.id),
);

// The actions that write, which the server refuses a Viewer: where the host
// lists them, they are switched off and say why, as in the trace window.
// Annotate also reads what others noted, so this menu leaves it on.
const VIEWER_OFF_ACTIONS = {
  queue: "add to an annotation queue",
  dataset: "add to a dataset",
  tags: "add tags",
};

const VoiceActionsDropdown = ({ onAction, actions = VOICE_ACTIONS }) => {
  const [open, setOpen] = useState(false);
  const anchorRef = useRef(null);
  const isViewer = !useCanStartRuns();

  return (
    <>
      <ButtonBase
        ref={anchorRef}
        data-voice-actions-button
        onClick={() => setOpen((prev) => !prev)}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          gap: 0.5,
          height: 24,
          px: 1,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "4px",
          bgcolor: "background.paper",
          fontSize: 11,
          fontWeight: 500,
          fontFamily: "'Inter', sans-serif",
          color: "text.primary",
          whiteSpace: "nowrap",
          flexShrink: 0,
          "&:hover": {
            bgcolor: "background.neutral",
            borderColor: "text.disabled",
          },
        }}
      >
        <Iconify icon="solar:bolt-linear" width={13} />
        <span>Actions</span>
        <Iconify icon="solar:alt-arrow-down-linear" width={11} />
      </ButtonBase>

      <Menu
        open={open}
        anchorEl={anchorRef.current}
        onClose={() => setOpen(false)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{
          paper: {
            sx: {
              minWidth: 240,
              mt: 0.5,
              borderRadius: "8px",
              "& .MuiMenuItem-root": { fontSize: 11, py: 0.75, px: 1.25 },
            },
          },
        }}
        // Arrow keys reach a Viewer's switched-off items and their reason.
        MenuListProps={{ disabledItemsFocusable: isViewer }}
      >
        {actions.map((a) => {
          const off = isViewer && VIEWER_OFF_ACTIONS[a.id];
          // aria-disabled keeps the item focusable and under the pointer, so
          // its reason can be read; a click or Enter does nothing.
          const item = (
            <MenuItem
              key={a.id}
              aria-disabled={off ? true : undefined}
              disableRipple={Boolean(off)}
              onClick={() => {
                if (off) return;
                setOpen(false);
                onAction?.(a.id);
              }}
              dense
              sx={
                off
                  ? {
                      opacity: (theme) => theme.palette.action.disabledOpacity,
                      cursor: "default",
                      "&:hover": { backgroundColor: "transparent" },
                    }
                  : undefined
              }
            >
              <ListItemIcon>
                <Iconify icon={a.icon} width={14} />
              </ListItemIcon>
              <ListItemText
                primaryTypographyProps={{ fontSize: 11, fontWeight: 500 }}
              >
                {a.label}
              </ListItemText>
            </MenuItem>
          );
          if (!off) return item;
          return (
            <Tooltip
              key={a.id}
              title={viewerCant(off)}
              placement="left"
              describeChild
            >
              {item}
            </Tooltip>
          );
        })}
      </Menu>
    </>
  );
};

VoiceActionsDropdown.propTypes = {
  onAction: PropTypes.func,
  actions: PropTypes.array,
};

export default VoiceActionsDropdown;
