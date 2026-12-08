import { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Divider, Stack, Typography } from "@mui/material";
import Section from "src/components/section";
import Iconify from "src/components/iconify";
import { ConfirmDialog } from "src/components/custom-dialog";
import RunStatusBadge from "src/components/status-badge/StatusBadge";
import { fToNow } from "src/utils/format-time";
import { useDeleteConnection } from "src/api/integrations";
import PlatformLogo from "./PlatformLogo";
import StatusBadge from "./StatusBadge";

export default function GitHubConnectionsSection({
  connections,
  canManage,
  connecting,
  onAddOrganization,
  onManageOrganization,
}) {
  const [disconnectTarget, setDisconnectTarget] = useState(null);
  const { mutate: deleteConnection, isPending: deleting } =
    useDeleteConnection();

  const targetName =
    disconnectTarget?.display_name ||
    disconnectTarget?.external_project_name ||
    "GitHub";

  const handleConfirmDisconnect = () => {
    if (!disconnectTarget) return;
    deleteConnection(disconnectTarget.id, {
      onSuccess: () => setDisconnectTarget(null),
    });
  };

  return (
    <>
      <Section variant="panel" sx={{ p: 0, overflow: "hidden" }}>
        <Box
          sx={{
            px: 2,
            py: 1.5,
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 1.5,
            flexWrap: "wrap",
          }}
        >
          <Stack direction="row" alignItems="center" spacing={1.5} minWidth={0}>
            <PlatformLogo platform="github" size={24} />
            <Box minWidth={0}>
              <Typography
                sx={{
                  typography: "m3",
                  fontWeight: 600,
                  color: "text.primary",
                }}
              >
                GitHub ({connections.length})
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                Shared across all workspaces in this organization
              </Typography>
            </Box>
          </Stack>
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            startIcon={<Iconify icon="solar:add-circle-linear" width={16} />}
            onClick={onAddOrganization}
            disabled={!canManage || connecting}
            sx={{ flexShrink: 0, borderColor: "divider" }}
          >
            Add GitHub organization
          </Button>
        </Box>

        <Divider />

        {connections.map((conn, index) => {
          const accountName =
            conn.display_name ||
            conn.displayName ||
            conn.external_project_name ||
            conn.externalProjectName ||
            "GitHub";
          const createdAt = conn.created_at || conn.createdAt;
          const isActive = conn.status === "active";

          return (
            <Box key={conn.id}>
              {index > 0 && <Divider />}
              <Box
                sx={{
                  px: 2,
                  py: 1.25,
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 1.5,
                  flexWrap: "wrap",
                }}
              >
                <Box minWidth={0} flex={1}>
                  <Stack direction="row" alignItems="center" spacing={1}>
                    <Typography
                      noWrap
                      title={accountName}
                      sx={{
                        typography: "s1",
                        fontWeight: 600,
                        color: "text.primary",
                      }}
                    >
                      {accountName}
                    </Typography>
                    {isActive ? (
                      <RunStatusBadge
                        status="connected"
                        icon={
                          <Iconify icon="solar:check-circle-bold" width={14} />
                        }
                      />
                    ) : (
                      <StatusBadge status={conn.status} />
                    )}
                  </Stack>
                  <Typography
                    sx={{ typography: "s3", color: "text.secondary" }}
                  >
                    {!isActive && conn.status_message
                      ? conn.status_message
                      : createdAt
                        ? `Connected ${fToNow(createdAt)}`
                        : "Organization-wide"}
                  </Typography>
                </Box>

                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={1}
                  sx={{ flexShrink: 0 }}
                >
                  <Button
                    variant="outlined"
                    color="inherit"
                    size="small"
                    onClick={() => onManageOrganization(conn)}
                    disabled={!canManage || connecting}
                    sx={{ borderColor: "divider" }}
                  >
                    Manage on GitHub
                  </Button>
                  <Button
                    variant="text"
                    color="inherit"
                    size="small"
                    onClick={() => setDisconnectTarget(conn)}
                    disabled={!canManage}
                  >
                    Disconnect
                  </Button>
                </Stack>
              </Box>
            </Box>
          );
        })}
      </Section>

      <ConfirmDialog
        open={Boolean(disconnectTarget)}
        onClose={() => setDisconnectTarget(null)}
        closeDisabled={deleting}
        title={`Disconnect ${targetName}?`}
        content="This removes the GitHub App connection for this organization across all workspaces. Agents using its private repositories will stop syncing until reconnected."
        action={
          <Button
            variant="contained"
            color="error"
            size="small"
            onClick={handleConfirmDisconnect}
            disabled={deleting}
          >
            {deleting ? "Disconnecting…" : "Disconnect"}
          </Button>
        }
      />
    </>
  );
}

GitHubConnectionsSection.propTypes = {
  connections: PropTypes.arrayOf(PropTypes.object).isRequired,
  canManage: PropTypes.bool.isRequired,
  connecting: PropTypes.bool,
  onAddOrganization: PropTypes.func.isRequired,
  onManageOrganization: PropTypes.func.isRequired,
};
