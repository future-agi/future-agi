import PropTypes from "prop-types";
import React, { useState } from "react";
import { useNavigate } from "react-router-dom";
import { useSnackbar } from "notistack";
import {
  Box,
  Button,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import {
  useAgentEnvironments,
  useDeleteAgent,
} from "src/api/agents/agentDetail";
import { useAuthContext } from "src/auth/hooks";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { CONNECTED_AGENTS_PATH } from "../../agentsTabs";
import { isTestedByEnvironment } from "src/sections/common/agents/connectedAgentLabels";
import { deleteBlockedReason } from "./agentDelete";
import VoiceCredentialsDialog from "./VoiceCredentialsDialog";

/**
 * The header's More menu: Delete. A blocked delete says why in the item
 * itself, so the item stays reachable from the keyboard.
 */
export default function AgentMoreMenu({ agent }) {
  const navigate = useNavigate();
  const { enqueueSnackbar } = useSnackbar();
  const { role } = useAuthContext();
  const canDelete = !!RolePermission.SIMULATION_AGENT[PERMISSIONS.DELETE][role];
  const canReenter =
    agent.connected &&
    agent.agentKind !== "source" &&
    [agent.provider, agent.source].some((value) =>
      ["vapi", "bland"].includes(value),
    ) &&
    !!RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role];
  // The edit route refuses an agent an environment manages (409
  // managed_by_environment), so its credentials change from there.
  const managed = Boolean(agent.managedByEnvironment);
  const [reentering, setReentering] = useState(false);
  const [anchor, setAnchor] = useState(null);
  const [confirm, setConfirm] = useState(false);
  const remove = useDeleteAgent(agent.id);
  const environments = useAgentEnvironments(agent.id, {
    enabled: Boolean(anchor) && isTestedByEnvironment(agent),
  });
  const blocked = deleteBlockedReason(agent, environments.data);

  const onDelete = () =>
    remove.mutate(undefined, {
      onSuccess: () => {
        enqueueSnackbar(`${agent.name} deleted`, { variant: "success" });
        navigate(CONNECTED_AGENTS_PATH);
      },
      onError: (error) =>
        enqueueSnackbar(errorMessage(error, "Couldn't delete this agent"), {
          variant: "error",
        }),
    });

  if (!canDelete && !canReenter) return null;

  return (
    <>
      <IconButton
        size="small"
        aria-label="More actions"
        aria-haspopup="menu"
        aria-expanded={anchor ? "true" : undefined}
        onClick={(e) => setAnchor(e.currentTarget)}
        sx={{ color: "text.secondary" }}
      >
        <Iconify icon="solar:menu-dots-bold" width={18} />
      </IconButton>
      <Menu
        anchorEl={anchor}
        open={!!anchor}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ paper: { sx: { minWidth: 220, maxWidth: 300, mt: 0.5 } } }}
        MenuListProps={{ disabledItemsFocusable: true }}
      >
        {canReenter && (
          <MenuItem
            disabled={managed}
            onClick={() => {
              setAnchor(null);
              setReentering(true);
            }}
          >
            <ListItemText
              primary="Re-enter voice credentials"
              secondary={
                managed
                  ? "An environment manages this agent; change it from there."
                  : null
              }
              primaryTypographyProps={{ typography: "s1" }}
              secondaryTypographyProps={{
                typography: "s2",
                sx: { whiteSpace: "normal" },
              }}
            />
          </MenuItem>
        )}
        {canDelete && (
          <MenuItem
            disabled={!!blocked}
            onClick={() => {
              setAnchor(null);
              setConfirm(true);
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:trash-bin-minimalistic-linear" width={14} />
            </ListItemIcon>
            <ListItemText
              primary="Delete"
              secondary={blocked}
              primaryTypographyProps={{ typography: "s1" }}
              secondaryTypographyProps={{
                typography: "s2",
                sx: { whiteSpace: "normal" },
              }}
            />
          </MenuItem>
        )}
      </Menu>
      {reentering && canReenter && !managed && (
        <VoiceCredentialsDialog
          agent={agent}
          onClose={() => setReentering(false)}
        />
      )}
      <ConfirmDialog
        open={confirm}
        onClose={() => setConfirm(false)}
        title={`Delete ${agent.name}?`}
        content={
          <Typography sx={{ typography: "s2_1", color: "text.secondary" }}>
            <Box component="span" sx={{ fontWeight: 500 }}>
              {agent.name}
            </Box>{" "}
            and its versions are removed from Connected agents. Runs that
            already happened keep their results.
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            disabled={remove.isPending}
            onClick={onDelete}
          >
            Delete
          </Button>
        }
      />
    </>
  );
}

AgentMoreMenu.propTypes = { agent: PropTypes.object.isRequired };
