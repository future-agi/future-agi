import React, { useState } from "react";
import PropTypes from "prop-types";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Divider,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import { useAuthContext } from "src/auth/hooks";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import ConfirmDialog from "../../components/ConfirmDialog";
import { useToggleGroupKeyboardNav } from "../../components/useToggleGroupKeyboardNav";
import EventTime from "../../components/EventTime";
import GatewayEmptyState from "../../components/GatewayEmptyState";
import CopyReferenceButton from "../components/CopyReferenceButton";
import { consentError, listConsents, revokeConsent } from "./consentApi";

// Scopes are protocol strings; the card names what each one lets a client do.
const SCOPE_WORDS = {
  "tools:read": "List tools",
  "tools:call": "Call tools",
  "mcp:tools": "Use tools",
  "resources:read": "Read resources",
  "prompts:read": "Read prompts",
};
const permissionWords = (scopes = []) =>
  scopes.map((scope) => SCOPE_WORDS[scope] || scope).join(", ");

// Who approved the connection and where, leaving out whatever is unknown so
// the line never ends on an empty value.
function approvedBy(row) {
  const name = row.user?.name?.trim();
  const org = row.organization?.name?.trim();
  if (name && org) return `Approved by ${name} in ${org} · `;
  if (name) return `Approved by ${name} · `;
  if (org) return `Approved in ${org} · `;
  return "Approved ";
}

const cardButton = { height: 32, borderRadius: "6px" };

export default function MCPClientsTab() {
  const { currentOrganizationId } = useOrganization();
  const { user } = useAuthContext();
  const { canEdit } = useGatewayAdmin();
  return (
    <ClientGrants
      key={`${currentOrganizationId}:${user?.id}:${canEdit}`}
      organizationId={currentOrganizationId}
      userId={user?.id}
      canSeeOrganization={canEdit}
    />
  );
}

function ClientGrants({ organizationId, userId, canSeeOrganization }) {
  const [scope, setScope] = useState("self");
  const [selected, setSelected] = useState(null);
  const [revoking, setRevoking] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const client = useQueryClient();
  const selectScope = (nextScope) => {
    setScope(nextScope);
    setSelected(null);
    setError("");
  };
  const scopeOptions = [
    { value: "self", label: "My connections" },
    { value: "organization", label: "Organization clients" },
  ];
  const { getItemProps } = useToggleGroupKeyboardNav({
    values: scopeOptions.map((opt) => opt.value),
    value: scope,
    onSelect: selectScope,
  });
  const queryKey = ["gateway-mcp-consents", organizationId, userId, scope];
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) => listConsents(scope, organizationId, signal),
    enabled: Boolean(organizationId && userId),
    staleTime: 0,
    retry: false,
  });
  async function revoke() {
    if (revoking || !selected?.can_revoke) return;
    setRevoking(true);
    setError("");
    try {
      const result = await revokeConsent(selected.id, organizationId);
      if (result.revoked !== true) throw new Error("Not revoked");
      setSelected(null);
      setNotice(
        "Access revoked. Refresh is blocked; existing access tokens expire within 15 minutes.",
      );
      await client.invalidateQueries({
        queryKey: ["gateway-mcp-consents", organizationId, userId],
      });
    } catch (err) {
      setError(
        consentError(
          err,
          "Access could not be revoked. Try again or refresh the list.",
        ),
      );
    } finally {
      setRevoking(false);
    }
  }
  return (
    <Stack spacing={2}>
      <Box>
        <Typography component="h2" variant="subtitle1" sx={{ fontWeight: 600 }}>
          MCP clients
        </Typography>
        <Typography variant="body2" color="text.secondary">
          Clients you authorized to use this organization’s gateway. Each
          connection belongs to the person who approved it.
        </Typography>
      </Box>
      {canSeeOrganization && (
        <ToggleButtonGroup
          size="small"
          exclusive
          value={scope}
          onChange={(_, value) => {
            if (value) selectScope(value);
          }}
          aria-label="Connections scope"
        >
          {scopeOptions.map((opt, index) => (
            <ToggleButton
              key={opt.value}
              value={opt.value}
              {...getItemProps(opt.value, index)}
            >
              {opt.label}
            </ToggleButton>
          ))}
        </ToggleButtonGroup>
      )}
      {notice && (
        <Alert severity="success" onClose={() => setNotice("")}>
          {notice}
        </Alert>
      )}
      {error && !selected && <Alert severity="error">{error}</Alert>}
      {query.isLoading && (
        <Stack direction="row" spacing={2}>
          <CircularProgress size={20} />
          <Typography role="status" variant="body2">
            Loading MCP clients…
          </Typography>
        </Stack>
      )}
      {query.isError && (
        <Alert
          severity="error"
          action={
            <Button variant="outlined" onClick={() => query.refetch()}>
              Try again
            </Button>
          }
        >
          Could not load MCP clients. Refresh the list to try again.
        </Alert>
      )}
      {!query.isError && query.data?.length === 0 && (
        <GatewayEmptyState
          icon="mcp"
          title="No MCP clients connected"
          description={
            scope === "self"
              ? "Sign in from your MCP client and approve access to connect it. It then appears here."
              : "No one has authorized an MCP client in this organization yet. Clients appear here once someone signs in from one and approves access."
          }
        />
      )}
      {!query.isError &&
        query.data?.map((row) => (
          <Stack
            component="article"
            aria-label={`${row.client_name} connection`}
            spacing={1.5}
            key={row.id}
            sx={{
              p: 2,
              border: 1,
              borderColor: "divider",
              borderRadius: 1,
              overflowWrap: "anywhere",
            }}
          >
            <Stack
              direction={{ xs: "column", sm: "row" }}
              justifyContent="space-between"
              spacing={1}
            >
              <Box>
                <Typography variant="subtitle2">{row.client_name}</Typography>
              </Box>
              <Stack direction="row" spacing={0.5} alignItems="center">
                {row.client_id && (
                  <CopyReferenceButton
                    value={row.client_id}
                    variant="outlined"
                    color="inherit"
                    sx={cardButton}
                  />
                )}
                {row.can_revoke && (
                  <Button
                    size="small"
                    variant="outlined"
                    color="error"
                    sx={cardButton}
                    onClick={() => {
                      setError("");
                      setSelected(row);
                    }}
                  >
                    Revoke
                  </Button>
                )}
              </Stack>
            </Stack>
            <Typography variant="body2">Resource: {row.resource}</Typography>
            <Typography variant="body2">
              Permissions: {permissionWords(row.scopes)}
            </Typography>
            <Typography variant="caption" color="text.secondary">
              {approvedBy(row)}
              <EventTime value={row.granted_at} />
            </Typography>
          </Stack>
        ))}
      <Divider />
      <Typography variant="caption" color="text.secondary">
        Revoking a connection immediately blocks its refresh tokens. Existing
        access tokens can remain valid for up to 15 minutes. Other people’s
        connections are read-only.
      </Typography>
      <ConfirmDialog
        open={Boolean(selected)}
        onClose={() => {
          if (!revoking) setSelected(null);
        }}
        onConfirm={revoke}
        title={`Revoke ${selected?.client_name || "client"}?`}
        message={
          error ||
          "This stops the client from refreshing access to your account in this organization; existing access tokens expire within 15 minutes."
        }
        confirmLabel="Revoke access"
        isLoading={revoking}
        showClose
      />
    </Stack>
  );
}
ClientGrants.propTypes = {
  organizationId: PropTypes.string,
  userId: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  canSeeOrganization: PropTypes.bool.isRequired,
};
