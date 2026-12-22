import React, { Suspense, lazy, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import Collapse from "@mui/material/Collapse";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import { useAuthContext } from "src/auth/hooks";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { fetchConnectors } from "src/sections/falcon-ai/hooks/useFalconAPI";

const ConnectorSettingsPage = lazy(
  () =>
    import("src/sections/settings/falcon-ai-connectors/ConnectorSettingsPage"),
);

const LEGACY_FALCON_CONNECTORS_QUERY_KEY = [
  "gateway",
  "legacy-falcon-connectors",
];

const LEGACY_CONNECTOR_ALLOWED_ROLES = [
  "Owner",
  "Admin",
  "Member",
  "workspace_admin",
  "workspace_member",
];

function canManageLegacyConnectors(auth) {
  const orgRole = auth?.user?.organization_role;
  const workspaceRole = auth?.role;
  return Boolean(
    (orgRole && LEGACY_CONNECTOR_ALLOWED_ROLES.includes(orgRole)) ||
      (workspaceRole && LEGACY_CONNECTOR_ALLOWED_ROLES.includes(workspaceRole)),
  );
}

function LegacyFalconConnectorsBridgeContent() {
  const [expanded, setExpanded] = useState(false);

  const { data } = useQuery({
    queryKey: LEGACY_FALCON_CONNECTORS_QUERY_KEY,
    queryFn: fetchConnectors,
    retry: false,
    staleTime: 30_000,
  });

  const legacyOnlyConnectors = useMemo(() => {
    const results = data?.results || [];
    if (!Array.isArray(results)) return [];
    return results.filter(
      (connector) => connector && connector.source !== "gateway",
    );
  }, [data]);

  if (legacyOnlyConnectors.length === 0) {
    return null;
  }

  const count = legacyOnlyConnectors.length;
  const previewNames = legacyOnlyConnectors
    .slice(0, 3)
    .map((c) => c.name || c.id)
    .filter(Boolean)
    .join(", ");
  const extraCount = Math.max(0, count - 3);
  const nameSummary =
    previewNames && extraCount > 0
      ? `${previewNames} (+${extraCount} more)`
      : previewNames;

  return (
    <Box
      data-testid="legacy-falcon-connectors-bridge"
      sx={{ px: { xs: 2, md: 3 }, pt: 2 }}
    >
      <Alert
        severity="info"
        variant="outlined"
        action={
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            onClick={() => setExpanded((prev) => !prev)}
          >
            {expanded ? "Hide legacy connectors" : "Manage legacy connectors"}
          </Button>
        }
      >
        <AlertTitle>
          {count === 1
            ? "1 legacy Falcon connector found"
            : `${count} legacy Falcon connectors found`}
        </AlertTitle>
        <Typography variant="body2">
          {nameSummary ? `${nameSummary}: ` : ""}
          These connectors exist only in legacy Falcon MCP settings and are not
          yet in the Gateway catalog. Open the legacy manager below to edit,
          authenticate, test, or remove them.
        </Typography>
      </Alert>

      <Collapse in={expanded} unmountOnExit>
        <Box
          data-testid="legacy-falcon-connectors-panel"
          sx={{
            mt: 2,
            border: 1,
            borderColor: "divider",
            borderRadius: 1.5,
            overflow: "hidden",
          }}
        >
          <Suspense
            fallback={
              <Stack
                direction="row"
                alignItems="center"
                spacing={1.5}
                sx={{ p: 3 }}
              >
                <CircularProgress size={20} />
                <Typography variant="body2" color="text.secondary">
                  Loading legacy connectors...
                </Typography>
              </Stack>
            }
          >
            <ConnectorSettingsPage />
          </Suspense>
        </Box>
      </Collapse>
    </Box>
  );
}

export default function LegacyFalconConnectorsBridge() {
  const auth = useAuthContext();
  const canManage = canManageLegacyConnectors(auth);
  const {
    allowed: falconAllowed,
    isLoading: falconLoading,
    isError: falconError,
  } = useFeatureAllowed(CAPABILITY.FALCON_AI, { enabled: canManage });

  const falconConnectorsAvailable =
    falconAllowed && !falconLoading && !falconError;

  if (!canManage || !falconConnectorsAvailable) {
    return null;
  }

  return <LegacyFalconConnectorsBridgeContent />;
}
