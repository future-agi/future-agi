import React, { Suspense, lazy, useMemo, useState } from "react";
import PropTypes from "prop-types";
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

// The organization roles that may add a Chat connector.
const CONNECTOR_ADD_ROLES = ["Owner", "Admin"];

function canManageLegacyConnectors(auth) {
  const orgRole = auth?.user?.organization_role;
  const workspaceRole = auth?.role;
  return Boolean(
    (orgRole && LEGACY_CONNECTOR_ALLOWED_ROLES.includes(orgRole)) ||
      (workspaceRole && LEGACY_CONNECTOR_ALLOWED_ROLES.includes(workspaceRole)),
  );
}

function LegacyFalconConnectorsBridgeContent({ canAdd }) {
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

  const count = legacyOnlyConnectors.length;
  // A Chat connector needs nothing from the gateway, so the first one can be
  // added here whether MCP is on there or off. A server that refuses Chat's
  // list (no licence for Chat) refuses a new connector as well.
  const offerFirst =
    Boolean(data) && !data.legacyFailed && count === 0 && canAdd;

  if (count === 0 && !offerFirst) {
    return null;
  }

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
  const copy = offerFirst
    ? {
        open: "Add a Chat connector",
        close: "Hide Chat connectors",
        title: "Connect an MCP server to Chat",
        body: "Add an MCP server that only Chat uses. It applies to this workspace.",
      }
    : {
        open: "Manage Chat connectors",
        close: "Hide Chat connectors",
        title: count === 1 ? "1 Chat connector" : `${count} Chat connectors`,
        body: `${nameSummary ? `${nameSummary}. ` : ""}Only Chat uses these connectors. They are not in the Gateway catalog. Open the manager to edit, authenticate, test, or remove them.`,
      };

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
            {expanded ? copy.close : copy.open}
          </Button>
        }
      >
        <AlertTitle>{copy.title}</AlertTitle>
        <Typography variant="body2">{copy.body}</Typography>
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
                  Loading Chat connectors...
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

LegacyFalconConnectorsBridgeContent.propTypes = {
  canAdd: PropTypes.bool.isRequired,
};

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

  return (
    <LegacyFalconConnectorsBridgeContent
      canAdd={CONNECTOR_ADD_ROLES.includes(auth?.user?.organization_role)}
    />
  );
}
