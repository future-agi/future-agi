import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import { Button, CircularProgress, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { useChangeVersion } from "src/api/agents/agentDetail";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  isProviderSource,
  sourceLabel,
} from "src/sections/agent-playground/connected/connectedAgentLabels";
import { newVersionAction } from "src/sections/agent-playground/connected/detail/newVersionAction";
import { noCodeChangesLabel } from "src/sections/agent-playground/connected/detail/versionLabels";
import { T12 } from "../../buildDrawer/drawerStyles";

// The agent page's Sync, beside the version to test: an agent changed on its platform or
// branch is read again, and the version that matches it comes back picked.
export default function SyncVersionButton({ agent, onSynced }) {
  const { role } = useAuthContext();
  const canEdit = !!RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role];
  const change = useChangeVersion(agent.id);
  const next = newVersionAction(agent);
  if (next.kind !== "sync" || !canEdit) return null;
  const from = sourceLabel(agent.source);

  const sync = () =>
    change.mutate(
      { kind: "sync" },
      {
        onSuccess: (data) => {
          const label = data.version.version_name_display;
          // Up to date or new, the version synced is the one the platform has now.
          onSynced(data.version.id);
          if (data.up_to_date) {
            enqueueSnackbar(
              isProviderSource(agent.source)
                ? `${label} already matches what's on ${from}`
                : `${label} is already at the latest commit`,
              { variant: "info" },
            );
            return;
          }
          const unchanged = noCodeChangesLabel(
            data.version.no_code_changes_from,
          );
          enqueueSnackbar(
            `${label} synced from ${from}${unchanged ? `. ${unchanged}` : ""}`,
            { variant: "success" },
          );
        },
        onError: (e) => enqueueSnackbar(errorMessage(e), { variant: "error" }),
      },
    );

  return (
    <Tooltip title={next.hint}>
      <span>
        <Button variant="outlined"
          size="small"
          color="inherit"
          onClick={sync}
          disabled={change.isPending}
          startIcon={
            change.isPending ? (
              <CircularProgress size={12} color="inherit" />
            ) : (
              <Iconify icon={next.icon} width={13} />
            )
          }
          sx={{ ...T12, color: "text.secondary" }}
        >
          {change.isPending ? "Syncing" : `Sync from ${from}`}
        </Button>
      </span>
    </Tooltip>
  );
}
SyncVersionButton.propTypes = {
  agent: PropTypes.object.isRequired,
  onSynced: PropTypes.func.isRequired,
};
