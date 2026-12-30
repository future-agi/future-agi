import React, { useRef, useState } from "react";
import PropTypes from "prop-types";
import { Alert, Box, Button, Typography } from "@mui/material";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import CreateKeyDialog from "../keys/CreateKeyDialog";
import { Secret } from "../keys/OneTimeKeyReveal";
import { permits } from "../keys/keyRouteAccess";
import {
  GATEWAY_ADMIN_LEVEL,
  GATEWAY_VIEWER_KEY_REASON,
  WORKSPACE_WRITE_LEVEL,
} from "../constants/gatewayAdmin";
import { NO_RECORDING_CLASS } from "src/sections/omega/code/noRecording";

const READ_ONLY_WORKSPACE_ROLES = ["workspace_viewer", "workspace_operator"];

// A new gateway key needs the Member level or above in the organization and
// write access to the current workspace (agentcc/permissions.py
// CanManageGatewayAPIKeys). An organization Owner or Admin writes to every
// workspace; for a Member the workspace role decides. It is read from the role
// name, because wsLevel is the higher of the organization and workspace levels
// and so never shows a Member's lower workspace role. True only for a role that
// is known to be too low: until the roles load, the server decides.
function useKeyCreateDenied() {
  const { orgLevel, currentOrganizationId, isReady } = useOrganization();
  const { currentWorkspaceRole, isReady: workspaceReady } = useWorkspace();
  const level = orgLevel != null && orgLevel !== "" ? Number(orgLevel) : NaN;
  if (!isReady || !currentOrganizationId || !Number.isFinite(level)) {
    return false;
  }
  if (level < WORKSPACE_WRITE_LEVEL) return true;
  if (level >= GATEWAY_ADMIN_LEVEL || !workspaceReady) return false;
  return READ_ONLY_WORKSPACE_ROLES.includes(currentWorkspaceRole);
}

function Session({ gatewayId, route, children }) {
  const createDenied = useKeyCreateDenied();
  const [open, setOpen] = useState(false);
  const [reveal, setReveal] = useState(null);
  const secret = reveal?.secret || "";
  const blocked =
    reveal &&
    route &&
    !(
      permits(reveal.allowedModels, route.id) &&
      permits(reveal.allowedProviders, route.provider) &&
      permits(reveal.requestedModels ?? [], route.id) &&
      permits(reveal.requestedProviders ?? [], route.provider)
    );
  const active = useRef(true);
  React.useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
    };
  }, []);
  return (
    <Box className={NO_RECORDING_CLASS}>
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          flexWrap: "wrap",
          gap: 1,
          mb: 1,
        }}
      >
        <Typography typography="s2" color="text.secondary">
          {secret
            ? "This is the only time this secret is shown. Copy your key before leaving or forgetting it."
            : createDenied
              ? GATEWAY_VIEWER_KEY_REASON
              : "Create a personal key to fill this snippet."}
        </Typography>
        <Button
          size="small"
          variant="outlined"
          disabled={createDenied && !secret}
          onClick={() => (secret ? setReveal(null) : setOpen(true))}
        >
          {secret ? "Forget key" : "Create a key"}
        </Button>
      </Box>
      {secret && (
        <Box mb={2}>
          <Secret label="API key" value={secret} copyLabel="Copy key" />
        </Box>
      )}
      {blocked ? (
        <Alert severity="warning">
          The selected model does not match this key&apos;s access lists. Choose
          an allowed model or Discover models; no request was sent.
        </Alert>
      ) : (
        children(secret)
      )}
      {open && !createDenied && (
        <CreateKeyDialog
          open
          gatewayId={gatewayId}
          onClose={() => setOpen(false)}
          onCreated={(result) => {
            if (active.current) setReveal(result);
          }}
        />
      )}
    </Box>
  );
}
export default function GatewaySnippetKey(props) {
  const { user } = useSafeAuthContext();
  const { currentOrganizationId } = useOrganization();
  const { currentWorkspaceId } = useWorkspace();
  return (
    <Session
      key={`${user?.id}:${currentOrganizationId}:${currentWorkspaceId}:${props.gatewayId}`}
      {...props}
    />
  );
}
GatewaySnippetKey.propTypes = Session.propTypes = {
  gatewayId: PropTypes.string,
  route: PropTypes.shape({ id: PropTypes.string, provider: PropTypes.string }),
  children: PropTypes.func.isRequired,
};
