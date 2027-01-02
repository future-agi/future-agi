import React, { useState, useEffect } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Breadcrumbs,
  Chip,
  IconButton,
  Link,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { useNavigate } from "react-router";
import Iconify from "src/components/iconify";
import _ from "lodash";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

const STATUS_CONFIG = {
  pending: { color: "warning", icon: "solar:clock-circle-linear" },
  running: { color: "info", icon: "svg-spinners:ring-resize" },
  completed: { color: "success", icon: "solar:check-circle-linear" },
  failed: { color: "error", icon: "solar:close-circle-linear" },
  paused: { color: "default", icon: "solar:pause-circle-linear" },
};

const StatusChip = ({ status }) => {
  const normalized = (status || "").toLowerCase();
  const cfg = STATUS_CONFIG[normalized] || STATUS_CONFIG.pending;
  return (
    <Chip
      label={_.capitalize(normalized || "unknown")}
      size="small"
      color={cfg.color}
      variant="outlined"
      icon={<Iconify icon={cfg.icon} width={13} />}
      sx={{
        "& .MuiChip-icon": { ml: 0.5 },
      }}
    />
  );
};

StatusChip.propTypes = {
  status: PropTypes.string,
};

/**
 * TaskHeader — breadcrumb + editable name + project chip + status + actions
 *
 * Props:
 *   mode: "create" | "edit"
 *   name: string (current name)
 *   onNameChange?: (name) => void   — called on blur in edit mode
 *   projectName?: string            — read-only project name (edit mode)
 *   datasetName?: string            — source dataset of a dataset task (edit mode)
 *   status?: string                 — task status (edit mode)
 *   actions?: ReactNode             — extra action buttons (Rerun / Pause / Delete)
 *   nameEditable?: boolean          — allow editing the name (default: true)
 *   backTo?: string                 — path to navigate when the back arrow is clicked
 */
const TaskHeader = ({
  mode,
  name,
  onNameChange,
  projectName,
  datasetName,
  status,
  actions,
  nameEditable = true,
  backTo,
  selectionSummary,
}) => {
  const navigate = useNavigate();
  const { role } = useAuthContext();
  const canEditTask =
    RolePermission.OBSERVABILITY[PERMISSIONS.ADD_TASKS_ALERTS][role];
  const [editing, setEditing] = useState(false);
  const [draftName, setDraftName] = useState(name || "");

  // A new name from the server waits while somebody is typing one.
  useEffect(() => {
    if (!editing) setDraftName(name || "");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [name]);

  const handleSaveName = () => {
    setEditing(false);
    const trimmed = draftName.trim();
    if (trimmed && trimmed !== name && onNameChange) {
      onNameChange(trimmed);
    } else {
      setDraftName(name || "");
    }
  };

  return (
    <Box
      sx={{
        display: "flex",
        justifyContent: "space-between",
        alignItems: "center",
        flexWrap: "wrap",
        gap: 1,
        px: 2,
        py: 1.25,
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
        backgroundColor: "background.paper",
      }}
    >
      {/* On a phone the name, project and status take a full-width row of
          their own and wrap inside it, so the actions sit below them. */}
      <Box
        sx={(theme) => ({
          display: "flex",
          alignItems: "center",
          gap: 1.5,
          minWidth: 0,
          flex: 1,
          [theme.breakpoints.down("md")]: {
            flexWrap: "wrap",
            flexBasis: "100%",
            rowGap: 1,
          },
        })}
      >
        {backTo && (
          <Tooltip title="Back">
            <IconButton
              size="small"
              onClick={() => navigate(backTo)}
              sx={{ p: 0.25, color: "text.secondary" }}
            >
              <Iconify icon="solar:arrow-left-linear" width={18} />
            </IconButton>
          </Tooltip>
        )}
        <Breadcrumbs
          separator="/"
          sx={(theme) => ({
            fontSize: "11px",
            [theme.breakpoints.down("md")]: { flexBasis: "100%", minWidth: 0 },
          })}
        >
          <Link
            underline="hover"
            color="text.secondary"
            sx={{ cursor: "pointer", fontSize: "11px" }}
            onClick={() => navigate("/dashboard/tasks")}
          >
            Tasks
          </Link>
          {editing ? (
            <TextField
              value={draftName}
              onChange={(e) => setDraftName(e.target.value)}
              onBlur={handleSaveName}
              onKeyDown={(e) => {
                if (e.key === "Enter") handleSaveName();
                if (e.key === "Escape") {
                  setDraftName(name || "");
                  setEditing(false);
                }
              }}
              size="small"
              autoFocus
              variant="standard"
              sx={{
                "& .MuiInputBase-input": {
                  fontSize: "11px",
                  fontWeight: 600,
                  py: 0.25,
                },
              }}
            />
          ) : (
            <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
              <Typography
                color="text.primary"
                fontWeight={600}
                component="h1"
                sx={{
                  fontSize: "11px",
                  // Breaks between words; a word is split only if it alone
                  // is wider than the line. Unlike break-word, it also lets
                  // a long name with no spaces shrink to the line on a phone.
                  overflowWrap: "anywhere",
                }}
              >
                {mode === "create" ? "Create task" : name || "Untitled task"}
              </Typography>
              {mode === "edit" && nameEditable && (
                <Tooltip title="Rename">
                  <IconButton
                    size="small"
                    onClick={() => setEditing(true)}
                    disabled={!canEditTask}
                    sx={{ p: 0.25, color: "text.secondary" }}
                  >
                    <Iconify icon="solar:pen-2-linear" width={13} />
                  </IconButton>
                </Tooltip>
              )}
            </Box>
          )}
        </Breadcrumbs>

        {mode === "edit" && datasetName && (
          <Chip
            label={datasetName}
            size="small"
            variant="outlined"
            icon={<Iconify icon="solar:database-linear" width={13} />}
            sx={{
              borderColor: "divider",
              "& .MuiChip-icon": { ml: 0.5 },
            }}
          />
        )}

        {mode === "edit" && projectName && (
          <Chip
            label={projectName}
            size="small"
            variant="outlined"
            icon={<Iconify icon="solar:folder-linear" width={13} />}
            sx={{
              borderColor: "divider",
              "& .MuiChip-icon": { ml: 0.5 },
            }}
          />
        )}

        {mode === "edit" && status && <StatusChip status={status} />}
      </Box>

      {actions && (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            flexWrap: "wrap",
          }}
        >
          {actions}
        </Box>
      )}
      {selectionSummary && (
        <Box sx={{ flexBasis: "100%", minWidth: 0 }}>{selectionSummary}</Box>
      )}
    </Box>
  );
};

TaskHeader.propTypes = {
  mode: PropTypes.oneOf(["create", "edit"]).isRequired,
  name: PropTypes.string,
  onNameChange: PropTypes.func,
  projectName: PropTypes.string,
  datasetName: PropTypes.string,
  status: PropTypes.string,
  actions: PropTypes.node,
  nameEditable: PropTypes.bool,
  backTo: PropTypes.string,
  selectionSummary: PropTypes.node,
};

export default TaskHeader;
