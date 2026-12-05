import { useState, type MouseEvent } from "react";
import {
  Box,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Tooltip,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { DRAFT_CHANGE_KIND } from "src/api/simulate-environments/scenarios";
import { isArchived } from "./scenarios.constants";

export interface ScenarioRowLike {
  id: string;
  name?: string;
  title?: string;
  scenarioKey?: string;
  critical?: boolean;
  draftChange?: string | null;
  lifecycle?: {
    state?: string;
    must_pass?: boolean;
  } | null;
}

export interface ScenarioRowMenuProps {
  row: ScenarioRowLike;
  editLocked?: boolean;
  lockTooltip?: string;
  mustPassDisabled?: boolean;
  onEdit?: (row: ScenarioRowLike) => void;
  onToggleMustPass?: (row: ScenarioRowLike) => void;
  onValidate?: (row: ScenarioRowLike) => void;
  onArchive?: (row: ScenarioRowLike) => void;
  onRemove?: (id: string) => void;
}

export default function ScenarioRowMenu({
  row,
  editLocked = false,
  lockTooltip = "Fork this environment to edit.",
  mustPassDisabled = false,
  onEdit,
  onToggleMustPass,
  onValidate,
  onArchive,
  onRemove,
}: ScenarioRowMenuProps) {
  const [anchorElement, setAnchorElement] = useState<HTMLElement | null>(null);
  const open = Boolean(anchorElement);
  const label = row.name || row.title || "scenario";
  const archived = isArchived(row);
  const isMustPass = Boolean(row.critical);
  const canLifecycleAct = Boolean(
    row.lifecycle &&
      row.scenarioKey &&
      row.draftChange !== DRAFT_CHANGE_KIND.ADDED,
  );

  const handleOpen = (event: MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation();
    setAnchorElement(event.currentTarget);
  };

  const handleClose = (event?: MouseEvent) => {
    event?.stopPropagation();
    setAnchorElement(null);
  };

  const runAction = (callback?: () => void) => (event: MouseEvent) => {
    event.stopPropagation();
    setAnchorElement(null);
    callback?.();
  };

  return (
    <>
      <Tooltip arrow title={editLocked ? lockTooltip : "More actions"}>
        <Box component="span" sx={{ display: "inline-flex" }}>
          <IconButton
            size="small"
            disabled={editLocked}
            aria-label={`More actions for ${label}`}
            aria-haspopup="menu"
            aria-expanded={open ? "true" : undefined}
            onClick={handleOpen}
            sx={{ color: "text.subtitle" }}
          >
            <Iconify icon="solar:menu-dots-bold" width={16} />
          </IconButton>
        </Box>
      </Tooltip>

      <Menu
        open={open}
        anchorEl={anchorElement}
        onClose={() => handleClose()}
        onClick={(event) => event.stopPropagation()}
        transitionDuration={0}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{
          paper: {
            sx: {
              minWidth: 184,
              bgcolor: (theme) =>
                theme.palette.mode === "dark"
                  ? theme.palette.grey[900]
                  : theme.palette.common.white,
              backgroundImage: "none",
              backdropFilter: "none",
              WebkitBackdropFilter: "none",
              "& .MuiMenuItem-root": { minHeight: 30, typography: "s2" },
              "& .MuiMenuItem-root .MuiListItemIcon-root": { minWidth: 26 },
            },
          },
        }}
      >
        {onToggleMustPass && (
          <MenuItem
            disabled={archived || mustPassDisabled}
            onClick={runAction(() => onToggleMustPass(row))}
          >
            <ListItemIcon>
              <Iconify icon="solar:shield-check-linear" width={15} />
            </ListItemIcon>
            <ListItemText
              primary={isMustPass ? "Remove must pass" : "Mark must pass"}
            />
          </MenuItem>
        )}

        {onEdit && (
          <MenuItem onClick={runAction(() => onEdit(row))}>
            <ListItemIcon>
              <Iconify icon="solar:pen-new-square-linear" width={15} />
            </ListItemIcon>
            <ListItemText primary="Edit scenario" />
          </MenuItem>
        )}

        {onArchive && canLifecycleAct && (
          <MenuItem onClick={runAction(() => onArchive(row))}>
            <ListItemIcon>
              <Iconify
                icon={
                  archived
                    ? "solar:restart-linear"
                    : "solar:archive-linear"
                }
                width={15}
              />
            </ListItemIcon>
            <ListItemText primary={archived ? "Restore" : "Archive…"} />
          </MenuItem>
        )}

        {onValidate && canLifecycleAct && !archived && (
          <MenuItem onClick={runAction(() => onValidate(row))}>
            <ListItemIcon>
              <Iconify icon="solar:check-circle-linear" width={15} />
            </ListItemIcon>
            <ListItemText primary="Validate" />
          </MenuItem>
        )}

        {onRemove && (
          <MenuItem
            disabled={archived}
            onClick={runAction(() => onRemove(row.id))}
          >
            <ListItemIcon
              sx={{ color: archived ? "text.disabled" : "text.secondary" }}
            >
              <Iconify icon="solar:trash-bin-trash-linear" width={15} />
            </ListItemIcon>
            <ListItemText
              primary="Remove from environment"
              primaryTypographyProps={{
                color: archived ? "text.disabled" : "text.primary",
              }}
            />
          </MenuItem>
        )}
      </Menu>
    </>
  );
}
