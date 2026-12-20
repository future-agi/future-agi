import React, { Suspense, lazy, useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  IconButton,
  Link,
  Menu,
  MenuItem,
  Typography,
} from "@mui/material";
import { Link as RouterLink } from "react-router-dom";

import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { useCanManageDeployments } from "src/sections/omega/code/manageRole";

import AttachErrorAlert from "./AttachErrorAlert";
import { agentRecordPath } from "./attachModel";
import { useAgentsAttachWrites, useProjectAttachment } from "./useAgentAttach";

// The dialog loads only when it is first opened, keeping the Observe page's
// own chunk within its budget.
const AttachAgentDialog = lazy(() => import("./AttachAgentDialog"));

/**
 * The Observe project header's agent control (hosted agent registry, D6).
 * Not in an agent: "Add to agent" (owner/admin only). In one: "Agent: <name> · <env>"
 * linking the agent's record, with Change and Remove from agent in its menu
 * for owners and admins. What it shows always comes from the server's agents
 * list, never ahead of it.
 */
export default function AgentAttachAction({ projectId, fullWidth = false }) {
  const canManage = useCanManageDeployments();
  const { attachment, data } = useProjectAttachment(projectId);
  const { remove } = useAgentsAttachWrites();
  // What each dialog acts on is taken when it opens, so the server's answer
  // updating the header mid-write never changes the target.
  const [dialog, setDialog] = useState(null); // null | {mode, current}
  const [menuAnchor, setMenuAnchor] = useState(null);
  const [removeTarget, setRemoveTarget] = useState(null);
  const menuId = useId();
  const removeTitleId = useId();

  // Shown once the list has answered; a later failed re-read keeps the last
  // answer (and any open dialog) in place.
  if (!projectId || data === undefined) return null;

  const agent = attachment?.agent;
  const env = attachment?.environment?.name;
  const label = agent ? `Agent: ${agent.name} · ${env}` : null;

  if (!agent && !canManage && !dialog && !removeTarget) return null;

  const closeRemove = () => {
    if (remove.isPending) return;
    setRemoveTarget(null);
    remove.reset();
  };

  const onRemove = () => {
    if (!removeTarget) return;
    remove.start(
      { agentId: removeTarget.agentId, env: removeTarget.env },
      { onSuccess: () => setRemoveTarget(null) },
    );
  };

  return (
    <>
      {agent ? (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.25,
            minWidth: 0,
            flexShrink: 1,
            height: 28,
            pl: 1.25,
            pr: canManage ? 0 : 1.25,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "6px",
            ...(fullWidth && { width: "100%" }),
          }}
        >
          <Iconify
            icon="solar:cpu-bolt-linear"
            width={14}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
          <Link
            component={RouterLink}
            to={agentRecordPath(agent.id)}
            underline="hover"
            color="text.primary"
            noWrap
            sx={{ fontSize: 12, fontWeight: 500, minWidth: 0, flex: 1 }}
          >
            {label}
          </Link>
          {canManage && (
            <>
              <IconButton
                size="small"
                aria-label="Agent actions"
                aria-haspopup="menu"
                aria-controls={menuAnchor ? menuId : undefined}
                aria-expanded={Boolean(menuAnchor)}
                onClick={(event) => setMenuAnchor(event.currentTarget)}
              >
                <Iconify icon="solar:alt-arrow-down-linear" width={14} />
              </IconButton>
              <Menu
                id={menuId}
                anchorEl={menuAnchor}
                open={Boolean(menuAnchor)}
                onClose={() => setMenuAnchor(null)}
                anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
                transformOrigin={{ vertical: "top", horizontal: "right" }}
              >
                <MenuItem
                  onClick={() => {
                    setMenuAnchor(null);
                    setDialog({
                      mode: "change",
                      current: { agentId: agent.id, env },
                    });
                  }}
                >
                  Change
                </MenuItem>
                <MenuItem
                  onClick={() => {
                    setMenuAnchor(null);
                    remove.reset();
                    setRemoveTarget({
                      agentId: agent.id,
                      name: agent.name,
                      env,
                      deployment: attachment?.environment?.deployment || null,
                    });
                  }}
                >
                  Remove from agent
                </MenuItem>
              </Menu>
            </>
          )}
        </Box>
      ) : (
        canManage && (
          <Button
            size="small"
            variant="outlined"
            onClick={() => setDialog({ mode: "add", current: null })}
            startIcon={<Iconify icon="solar:cpu-bolt-linear" width={16} />}
            sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
            fullWidth={fullWidth}
          >
            Add to agent
          </Button>
        )
      )}

      {dialog && (
        <Suspense fallback={null}>
          <AttachAgentDialog
            open
            mode={dialog.mode}
            projectId={projectId}
            current={dialog.current}
            onClose={() => setDialog(null)}
          />
        </Suspense>
      )}

      <ClosableDialog
        open={Boolean(removeTarget)}
        onClose={closeRemove}
        aria-labelledby={removeTitleId}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle id={removeTitleId} sx={{ typography: "m1", fontWeight: 600 }}>
          Remove from agent?
        </DialogTitle>
        <DialogContent>
          <DialogContentText>
            {removeTarget &&
              `This project leaves ${removeTarget.name} · ${removeTarget.env}.`}
          </DialogContentText>
          <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
            Its traces stay in Observe. The agent stops showing them under{" "}
            {removeTarget?.env}.
          </Typography>
          {remove.error && (
            <AttachErrorAlert
              error={remove.error}
              fallbackCause="Not removed"
              agents={data}
              projectId={String(projectId)}
              targetAgentId={removeTarget?.agentId}
              deploymentId={removeTarget?.deployment}
              onRetry={remove.retry}
              onFreshRetry={onRemove}
              pending={remove.isPending}
              sx={{ mt: 2 }}
            />
          )}
        </DialogContent>
        <DialogActions>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={closeRemove}
            disabled={remove.isPending}
          >
            Cancel
          </Button>
          <Button
            size="small"
            color="error"
            variant="contained"
            onClick={onRemove}
            disabled={!removeTarget || remove.isPending}
          >
            Remove
          </Button>
        </DialogActions>
      </ClosableDialog>
    </>
  );
}

AgentAttachAction.propTypes = {
  projectId: PropTypes.string,
  fullWidth: PropTypes.bool,
};
