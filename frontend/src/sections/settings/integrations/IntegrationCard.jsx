import { useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Typography,
  useTheme,
} from "@mui/material";
import Section from "src/components/section";
import { ClosableDialog } from "src/components/custom-dialog";
import { useLocation, useNavigate } from "react-router-dom";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { fToNow } from "src/utils/format-time";
import { fDateTime } from "src/utils/format-time";
import { useDeleteConnection } from "src/api/integrations";
import PlatformLogo from "./PlatformLogo";
import StatusBadge from "./StatusBadge";
import RunStatusBadge from "src/components/status-badge/StatusBadge";
import { INSTALL_FLOWS, SKIP_SYNC_SETTINGS_PLATFORMS } from "./constants";
import useIntegrationOAuthWindow from "./useIntegrationOAuthWindow";
import IntegrationAdminOnly from "./IntegrationAdminOnly";
import { useCanManageIntegrations } from "./access";
import { useAuthContext } from "src/auth/hooks";
import { ROLES } from "src/utils/rolePermissionMapping";

export default function IntegrationCard({ connection }) {
  const theme = useTheme();
  const navigate = useNavigate();
  const location = useLocation();
  const { role } = useAuthContext();
  const mayManage = useCanManageIntegrations();
  // A role not known yet holds nothing back. GitHub belongs to the whole
  // organization: its Owner or Admin only (can_manage_org_github).
  const canManage =
    !role ||
    (connection.platform === "github"
      ? [ROLES.OWNER, ROLES.ADMIN].includes(role)
      : mayManage);
  const isActionOnly = SKIP_SYNC_SETTINGS_PLATFORMS.includes(
    connection.platform,
  );
  const workspaceIntegrationsMatch = location.pathname.match(
    /^\/dashboard\/settings\/workspace\/([^/]+)\/integrations\/?$/,
  );
  const displayName =
    connection.display_name ||
    connection.displayName ||
    connection.external_project_name ||
    connection.externalProjectName ||
    "Unnamed";
  const hostUrl = connection.host_url || connection.hostUrl;
  const createdAt = connection.created_at || connection.createdAt;
  const totalTracesSynced =
    connection.total_traces_synced ?? connection.totalTracesSynced;
  const lastSyncedAt = connection.last_synced_at || connection.lastSyncedAt;

  const [disconnectOpen, setDisconnectOpen] = useState(false);
  const { mutate: deleteConnection, isPending: deleting } =
    useDeleteConnection();
  const installFlow = INSTALL_FLOWS[connection.platform];
  const oauthWindow = useIntegrationOAuthWindow({
    onFinished: () => setDisconnectOpen(false),
  });
  const lockReason =
    connection.platform === "slack" && oauthWindow.slackLockReason;
  const reconnecting =
    oauthWindow.status === "waiting" || oauthWindow.status === "checking";

  const handleClick = () => {
    if (isActionOnly) {
      setDisconnectOpen(true);
    } else {
      navigate(
        workspaceIntegrationsMatch
          ? paths.dashboard.settings.workspaceIntegrationDetail(
              workspaceIntegrationsMatch[1],
              connection.id,
            )
          : paths.dashboard.settings.integrationDetail(connection.id),
      );
    }
  };

  const handleDisconnect = () => {
    deleteConnection(connection.id, {
      onSuccess: () => setDisconnectOpen(false),
    });
  };

  const handleReconnect = () => {
    oauthWindow.open(connection.platform, { connectionId: connection.id });
  };

  return (
    <>
      <Section variant="panel" onClick={handleClick}>
        <Box
          display="flex"
          alignItems="center"
          gap={theme.spacing(1.5)}
          mb={theme.spacing(1)}
        >
          <PlatformLogo platform={connection.platform} size={28} />
          <Box flex={1} minWidth={0}>
            <Typography
              noWrap
              title={displayName}
              sx={{
                typography: "s2_1",
                fontWeight: "fontWeightSemiBold",
                color: "text.primary",
              }}
            >
              {displayName}
            </Typography>
            <Typography
              noWrap
              title={hostUrl}
              sx={{ typography: "s2", color: "text.tertiary" }}
            >
              {hostUrl || "—"}
            </Typography>
          </Box>
          {isActionOnly && connection.status === "active" ? (
            <RunStatusBadge
              status="connected"
              icon={<Iconify icon="solar:check-circle-bold" width={13} />}
            />
          ) : (
            <StatusBadge status={connection.status} />
          )}
        </Box>

        <Box
          display="flex"
          justifyContent="space-between"
          mt={theme.spacing(0.5)}
        >
          {isActionOnly ? (
            <>
              <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
                Action integration
              </Typography>
              <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
                {createdAt ? `Connected ${fToNow(createdAt)}` : ""}
              </Typography>
            </>
          ) : (
            <>
              <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
                {totalTracesSynced?.toLocaleString() || 0} traces
              </Typography>
              <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
                {lastSyncedAt
                  ? `Synced ${fToNow(lastSyncedAt)}`
                  : "Never synced"}
              </Typography>
            </>
          )}
        </Box>
      </Section>

      {isActionOnly && (
        <ClosableDialog
          open={disconnectOpen}
          onClose={() => setDisconnectOpen(false)}
          maxWidth={false}
          PaperProps={{ sx: { maxWidth: 560 } }}
          fullWidth
        >
          <DialogTitle>Manage {displayName}</DialogTitle>
          <DialogContent>
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              {installFlow
                ? `Connected ${createdAt ? fDateTime(createdAt) : "—"}. ${lockReason || installFlow.manageText}`
                : `Connected ${createdAt ? fDateTime(createdAt) : "—"}. Disconnecting will remove the API key and disable issue creation from Error Feed.`}
            </Typography>
            {oauthWindow.status === "waiting" && (
              <Alert
                severity="info"
                sx={{ mt: 2 }}
                action={
                  <Button
                    color="inherit"
                    size="small"
                    onClick={oauthWindow.focus}
                  >
                    Focus window
                  </Button>
                }
              >
                Complete {installFlow?.label || "integration"} authorization in
                the separate window.
              </Alert>
            )}
            {oauthWindow.status === "closed" && (
              <Alert
                severity="warning"
                sx={{ mt: 2 }}
                action={
                  <Button
                    color="inherit"
                    size="small"
                    onClick={oauthWindow.retry}
                  >
                    Try again
                  </Button>
                }
              >
                {installFlow?.label || "Integration"} authorization window was
                closed before completing.
              </Alert>
            )}
            {oauthWindow.status === "blocked" && (
              <Alert
                severity="warning"
                sx={{ mt: 2 }}
                action={
                  <Button
                    color="inherit"
                    size="small"
                    onClick={oauthWindow.retry}
                  >
                    Try again
                  </Button>
                }
              >
                Your browser blocked the {installFlow?.label || "integration"}{" "}
                authorization window. Allow pop-ups and try again.
              </Alert>
            )}
            {oauthWindow.status === "error" && (
              <Alert
                severity="error"
                sx={{ mt: 2 }}
                action={
                  <Button
                    color="inherit"
                    size="small"
                    onClick={oauthWindow.retry}
                  >
                    Try again
                  </Button>
                }
              >
                {oauthWindow.error ||
                  `Could not reconnect ${installFlow?.label || "integration"}. Please try again.`}
              </Alert>
            )}
          </DialogContent>
          <DialogActions>
            <Button
              onClick={() => {
                oauthWindow.dismiss();
                setDisconnectOpen(false);
              }}
              size="small"
            >
              Cancel
            </Button>
            {installFlow && (
              <IntegrationAdminOnly allowed={canManage}>
                <Button
                  onClick={handleReconnect}
                  size="small"
                  disabled={reconnecting || !canManage || !!lockReason}
                >
                  {reconnecting
                    ? "Connecting…"
                    : `Reconnect ${installFlow.label}`}
                </Button>
              </IntegrationAdminOnly>
            )}
            <IntegrationAdminOnly allowed={canManage}>
              <Button
                onClick={handleDisconnect}
                color="error"
                variant="contained"
                size="small"
                disabled={deleting || !canManage}
              >
                {deleting ? "Disconnecting…" : "Disconnect"}
              </Button>
            </IntegrationAdminOnly>
          </DialogActions>
        </ClosableDialog>
      )}
    </>
  );
}

IntegrationCard.propTypes = {
  connection: PropTypes.object.isRequired,
};
