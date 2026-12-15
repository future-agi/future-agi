import { useMCPReleaseFeatures } from "../../mcp/hooks/useMCPReleaseFeatures";
import { NOT_AVAILABLE_IN_DEPLOYMENT } from "src/sections/omega/shell/agent-infrastructure-nav";
import React, { useId } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Chip from "@mui/material/Chip";
import Link from "@mui/material/Link";
import Typography from "@mui/material/Typography";

import { paths } from "src/routes/paths";
import { RouterLink } from "src/routes/components";
import { DetailRow, GatewayStatusChip } from "../../components/frame";
import { GATEWAY_MONO } from "../../utils/fonts";
import { AdvancedDisclosure } from "./chips";
import {
  authName,
  denialText,
  isSignInCredential,
  isSignInServer,
  toolAccess,
  toolRuns,
} from "../catalog-model";
import ServedToolsPanel from "../../mcp/servers/ServedToolsPanel";
import {
  CONNECTOR_HELD_ACCESS,
  CONNECTOR_KEY_ACCESS,
  CONNECTOR_NO_VIRTUAL_SERVERS,
  connectorNoOwnVirtualServer,
} from "../../mcp/servers/connectorKeyAccess";

// Catalogue account facts and the tool rules stay separate from the
// runtime-backed served inventory below. The rules (the catalog's, or the ones
// stored when the app was added) never supply a live count or a fallback when
// the served read fails.
const SHARED = "One shared account for the organization";
const OWN = "Each person's own account";
const OWNERS = "Owners and Admins of this organization";

// A sign-in app lists its tools for each person's own account, not when it
// is added: the account tools panel lists them on the reader's account.
const OWN_ACCOUNT_TOOLS =
  "Your account's tools: These tools are listed for your own account, not for the whole organization.";

// Where keys reach an added connector's tools: never through the
// organization's access default; through the connector's own virtual server,
// which applies its approvals. A provider not added yet has no tools for a
// key to reach. A connector this release does not connect has none either:
// the gateway refuses every call to its tools.
// A member reads the facts only, never an admin's MCP > Virtual servers
// instructions.
function keyAccessText({
  server,
  provider,
  virtualServers,
  virtualServersOn,
  virtualServersOff,
  held,
  member,
  confirmed,
}) {
  if (!server) return null;
  const oauth = isSignInServer(server, provider);
  if (held)
    return oauth
      ? "Agents cannot call this app's tools."
      : CONNECTOR_HELD_ACCESS;
  if (oauth || server.credential_mode === "none") return null;
  if (confirmed) {
    if (virtualServersOff)
      return "Tool access settings are not available in this deployment.";
    if (!virtualServersOn) return "Tool access settings could not be checked.";
    if (!server.virtual_server)
      return "This connection has no separate tool access settings.";
    return "Agents use your organization's shared key. Tools that need approval still need it.";
  }
  if (virtualServersOff) return CONNECTOR_NO_VIRTUAL_SERVERS;
  if (member || !virtualServers) return null;
  return server.virtual_server
    ? CONNECTOR_KEY_ACCESS
    : connectorNoOwnVirtualServer(server.server_id);
}

function accountText(server) {
  if (server.credential_mode === "per_user") return OWN;
  if (server.credential_mode === "shared") return SHARED;
  if (server.credential_mode === "none") return "No account is needed.";
  return "Account type not listed";
}

function whoText(server) {
  return server?.credential_mode === "per_user"
    ? "Owners and Admins add it. Each person then signs in with their own account."
    : OWNERS;
}

// A tool's posture label. An allowed tool whose reason is approval_required
// runs once an Owner or Admin approves the call (MCP tools > Approvals).
const POSTURE_CHIPS = {
  allow: { tone: "healthy", label: "Allowed" },
  approval: { tone: "warning", label: "Needs approval" },
  deny: { tone: "neutral", label: "Blocked" },
};

const MISSING_DECLARATION = "The catalog does not list tools for this method.";
const RUNTIME_DISCOVERY_NOTE = "Tools are listed after you connect.";
const UNCHECKED_LIST = "The tool list has not been checked for this account.";
const UNKNOWN_LIST_NOTE =
  "A missing list does not mean read-only access or that tools are approved.";
const CATALOG_HEADING = "Tools listed in the catalog";
const HELD_LIST_NOTE =
  "These tools are listed for reference. You cannot add this app from the catalog.";
const READD = "Re-add this app to let its write tools run after an approval.";

// A tool on the server card carries the access the app's virtual server
// stores (allowed, approval_required, denied or excluded; the last two read
// Blocked); a tool from the catalog, its gateway posture and reason. Both
// name an approval the same way.
function postureOf(tool) {
  if (!tool.access && !["allow", "deny"].includes(tool.gateway_posture))
    return null;
  if (!toolRuns(tool)) return "deny";
  return (tool.access || tool.reason) === "approval_required"
    ? "approval"
    : "allow";
}

function policySummary(tools, stored) {
  const counts = { allow: 0, approval: 0, deny: 0 };
  for (const tool of tools) {
    const posture = postureOf(tool);
    if (posture) counts[posture] += 1;
  }
  const groups = [
    counts.allow && `${counts.allow} allowed without approval`,
    counts.approval &&
      `${counts.approval} ${counts.approval === 1 ? "needs" : "need"} approval`,
    counts.deny && `${counts.deny} blocked`,
  ].filter(Boolean);
  return groups.length
    ? `${stored ? "Saved rules" : "Catalog policy"}: ${groups.join(", ")}`
    : null;
}

// The line under a tool: what it does where it runs, else why the gateway
// blocks it. A tool on the server card takes them from the tool the catalog
// declares under its name.
function noteOf(tool, declared) {
  if (postureOf(tool) !== "deny") {
    const source = tool.access ? declared || {} : tool;
    return source.title || source.description;
  }
  const reason = tool.access
    ? declared?.gateway_posture === "deny"
      ? declared.reason
      : null
    : tool.reason;
  return reason === "generic_tool"
    ? "This tool takes a requested operation that the policy can't verify."
    : denialText(reason);
}

// A tool an access rule on the app's virtual server denies while the catalog
// now lets it run after an approval: the app was added before tool
// approvals. Not a tool the virtual server excludes (access excluded): an
// admin chose that, and re-adding the app would undo it.
function deniedBeforeApprovals(tool, declared) {
  return (
    tool.access === "denied" &&
    declared?.gateway_posture === "allow" &&
    declared.reason === "approval_required"
  );
}

// The virtual server's slug and whether its live served tools can be read,
// for the one Advanced details control.
function useAdvancedFacts({ gatewayId, server, canManage }) {
  const features = useMCPReleaseFeatures(gatewayId);
  // Shown while the status loads or fails; a switch that is off says so.
  const virtualServers =
    features.shown?.virtualServers ?? features.virtualServers;
  const virtualServersOff = features.off?.virtualServers === true;
  const virtualServer = virtualServersOff
    ? server?.virtual_server?.slug && NOT_AVAILABLE_IN_DEPLOYMENT
    : virtualServers
      ? server?.virtual_server?.slug
      : null;
  const served = canManage && Boolean(gatewayId && server?.virtual_server);
  return {
    virtualServers,
    virtualServersOn: features.virtualServers === true,
    virtualServersOff,
    virtualServer,
    served,
  };
}

// The virtual server and its live served tools (key and group pickers): for
// inspecting the gateway, not for reading the app. The drawer puts them under
// its one Advanced details control; nothing when there is neither.
export function AccessAdvanced({ gatewayId, server, canManage = false }) {
  const { virtualServer, served } = useAdvancedFacts({
    gatewayId,
    server,
    canManage,
  });
  if (!virtualServer && !served) return null;
  return (
    <Box sx={{ mt: 1 }}>
      {virtualServer && (
        <DetailRow label="Virtual server" mono>
          {virtualServer}
        </DetailRow>
      )}
      {served && (
        <Box sx={{ mt: virtualServer ? 1.5 : 0 }}>
          <ServedToolsPanel
            key={server.server_id}
            gatewayId={gatewayId}
            serverId={server.server_id}
            virtualServer={
              server.virtual_server.id || server.virtual_server.slug
            }
          />
        </Box>
      )}
    </Box>
  );
}

AccessAdvanced.propTypes = {
  gatewayId: PropTypes.string,
  canManage: PropTypes.bool,
  server: PropTypes.object,
};

// The tools the bundled catalog lists for an app the catalog API lists with
// no provider (a held app): a read-only list of their names, the same for
// every reader, with no rule, no Try a tool and no access control.
export function CatalogToolList({ tools }) {
  const headingId = useId();
  if (!tools?.length) return null;
  return (
    <Box
      component="section"
      aria-labelledby={headingId}
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      <Typography
        id={headingId}
        component="h3"
        typography="s1"
        fontWeight="fontWeightMedium"
        color="text.primary"
      >
        {CATALOG_HEADING}
      </Typography>
      <Box
        component="ul"
        sx={{
          listStyle: "none",
          m: 0,
          p: 0,
          border: 1,
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        {tools.map((tool, index) => (
          <Box
            component="li"
            key={tool.name}
            sx={{
              px: 1.5,
              py: 1,
              borderTop: index ? 1 : 0,
              borderColor: "divider",
            }}
          >
            <Typography
              data-testid="catalog-tool-name"
              typography="s2_1"
              color="text.primary"
              sx={{ fontFamily: GATEWAY_MONO, overflowWrap: "anywhere" }}
            >
              {tool.name}
            </Typography>
            {tool.title && (
              <Typography typography="s2" color="text.secondary">
                {tool.title}
              </Typography>
            )}
          </Box>
        ))}
      </Box>
      <Typography typography="s2" color="text.secondary">
        {HELD_LIST_NOTE}
      </Typography>
    </Box>
  );
}

CatalogToolList.propTypes = {
  tools: PropTypes.arrayOf(
    PropTypes.shape({ name: PropTypes.string, title: PropTypes.string }),
  ),
};

function ToolFacts({
  provider,
  server,
  method,
  held,
  refused,
  signsIn,
  canListAccountTools,
  mayReadd,
  handingOff,
}) {
  const stored = Array.isArray(server?.tools);
  const tools = stored ? server.tools : provider?.tools || [];
  const declared = new Map(
    (provider?.tools || []).map((tool) => [tool.name, tool]),
  );
  const total = tools.length;
  const readd =
    mayReadd &&
    !refused &&
    tools.some((tool) => deniedBeforeApprovals(tool, declared.get(tool.name)));
  const unknown = !stored && !total;
  const summary = !refused && policySummary(tools, stored);
  const title = stored
    ? "Tools recorded at setup"
    : (total > 0 || method) &&
      (method ? `${CATALOG_HEADING} for ${method}` : CATALOG_HEADING);
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      {title && (
        <Typography
          component="h4"
          typography="s2"
          fontWeight="fontWeightMedium"
          color="text.primary"
        >
          {title}
        </Typography>
      )}
      {server && !stored && (
        <Typography typography="s2" color="text.secondary">
          {UNCHECKED_LIST}
        </Typography>
      )}
      {total > 0 && (
        <Typography typography="s2" color="text.secondary">
          {stored
            ? "These are the tools and access rules recorded when this app was added."
            : held
              ? HELD_LIST_NOTE
              : "This is the catalog list, not a check of your account."}
        </Typography>
      )}
      {unknown && (
        <>
          {!server && (
            <>
              <Typography typography="s2" color="text.secondary">
                {MISSING_DECLARATION}
              </Typography>
              <Typography typography="s2" color="text.secondary">
                {RUNTIME_DISCOVERY_NOTE}
              </Typography>
            </>
          )}
          {handingOff && (
            <Typography typography="s2" color="text.secondary">
              {isSignInCredential(provider?.credential) &&
              provider.account_modes?.includes("user")
                ? "An admin sets up sign-in first. Then sign in to see which tools your account lists."
                : "The catalog hasn’t listed tools for this method. Ask an admin to set up the app."}
            </Typography>
          )}
          <Typography typography="s2" color="text.secondary">
            {UNKNOWN_LIST_NOTE}
          </Typography>
        </>
      )}
      {stored && !total && !canListAccountTools && (
        <DetailRow label="Tools">
          No tools were recorded when this app was added.
        </DetailRow>
      )}
      {server?.credential_mode === "per_user" &&
        (canListAccountTools || signsIn) &&
        (canListAccountTools ? (
          <DetailRow label={total > 0 ? "Account tools" : "Tools"}>
            {OWN_ACCOUNT_TOOLS}
          </DetailRow>
        ) : (
          <Typography typography="s2" color="text.secondary">
            {OWN_ACCOUNT_TOOLS}
          </Typography>
        ))}
      {summary && (
        <Typography typography="s2" color="text.secondary">
          {summary}
        </Typography>
      )}
      {total > 0 && (
        <Box
          component="ul"
          sx={{
            listStyle: "none",
            m: 0,
            p: 0,
            border: 1,
            borderColor: "divider",
            borderRadius: 1.25,
            overflow: "hidden",
            bgcolor: "background.paper",
          }}
        >
          {tools.map((tool, index) => {
            const chip = POSTURE_CHIPS[postureOf(tool)];
            const note = noteOf(tool, declared.get(tool.name));
            const access = toolAccess(tool, declared.get(tool.name));
            return (
              <Box
                component="li"
                key={tool.name}
                sx={{
                  display: "flex",
                  gap: 1.25,
                  alignItems: "flex-start",
                  justifyContent: "space-between",
                  px: 1.5,
                  py: 1.125,
                  borderTop: index ? 1 : 0,
                  borderColor: "divider",
                  transition: "background-color 120ms ease",
                  "&:hover": { bgcolor: "action.hover" },
                }}
              >
                <Box sx={{ minWidth: 0 }}>
                  <Typography
                    typography="s2_1"
                    color="text.primary"
                    sx={{ fontFamily: GATEWAY_MONO, overflowWrap: "anywhere" }}
                  >
                    {tool.name}
                  </Typography>
                  {note && (
                    <Typography typography="s2" color="text.secondary">
                      {note}
                    </Typography>
                  )}
                </Box>
                {/* Read or Write, then whether the gateway lets it run. */}
                <Box
                  sx={{
                    display: "flex",
                    flexWrap: "wrap",
                    justifyContent: "flex-end",
                    alignItems: "center",
                    gap: 0.5,
                    flexShrink: 0,
                  }}
                >
                  {access && (
                    <Chip
                      size="small"
                      variant="outlined"
                      color={access === "Write" ? "warning" : "default"}
                      label={access}
                      sx={(theme) => ({
                        typography: "s3",
                        ...(access === "Write" && {
                          bgcolor: theme.palette.status?.warning?.bg,
                          color: theme.palette.status?.warning?.fg,
                          borderColor: theme.palette.status?.warning?.border,
                          fontWeight: 500,
                        }),
                      })}
                    />
                  )}
                  {chip && !refused && (
                    <GatewayStatusChip
                      tone={chip.tone}
                      label={chip.label}
                      showIcon={false}
                    />
                  )}
                </Box>
              </Box>
            );
          })}
        </Box>
      )}
      {readd && (
        <Typography typography="s2" color="text.secondary">
          {READD}
        </Typography>
      )}
    </Box>
  );
}

ToolFacts.propTypes = {
  provider: PropTypes.object,
  server: PropTypes.object,
  method: PropTypes.string,
  held: PropTypes.bool,
  refused: PropTypes.bool,
  signsIn: PropTypes.bool,
  canListAccountTools: PropTypes.bool,
  mayReadd: PropTypes.bool,
  handingOff: PropTypes.bool,
};

export default function AccessControl({
  connectionMethod,
  provider,
  offeredProviders,
  server,
  gatewayId,
  canManage = false,
  held = false,
  advanced = true,
  member = false,
  signsIn = false,
  canListAccountTools = false,
  unavailable = false,
  confirmed = false,
  handingOff = false,
}) {
  const {
    virtualServers,
    virtualServersOn,
    virtualServersOff,
    virtualServer,
    served,
  } = useAdvancedFacts({ gatewayId, server, canManage });
  const headingId = useId();
  const keyAccess = keyAccessText({
    server,
    provider,
    virtualServers,
    virtualServersOn,
    virtualServersOff,
    held,
    member,
    confirmed,
  });
  const editableAccess =
    canManage &&
    !member &&
    confirmed &&
    !held &&
    virtualServersOn &&
    Boolean(server?.virtual_server) &&
    !isSignInServer(server, provider) &&
    server?.credential_mode !== "none";
  const blocked = held || (unavailable && !server);
  return (
    <Box
      component="section"
      aria-labelledby={headingId}
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      <Typography
        id={headingId}
        component="h3"
        typography="s1"
        fontWeight="fontWeightMedium"
        color="text.primary"
      >
        Access control
      </Typography>
      {connectionMethod && (
        <DetailRow label="Selected connection method">
          {connectionMethod}
        </DetailRow>
      )}
      {(server || !offeredProviders?.length) && (
        <DetailRow label="Who can connect">{whoText(server)}</DetailRow>
      )}
      {server && <DetailRow label="Account">{accountText(server)}</DetailRow>}
      {keyAccess && (
        <Typography typography="s2" color="text.secondary">
          {keyAccess}
        </Typography>
      )}
      {editableAccess && (
        <Box>
          <Link
            component={RouterLink}
            href={`${paths.dashboard.gateway.mcp}?tab=virtual`}
            color="text.link"
            sx={{
              display: "inline-flex",
              alignItems: "center",
              minHeight: { xs: 44, sm: undefined },
            }}
          >
            Manage tool access
          </Link>
        </Box>
      )}
      {offeredProviders?.length
        ? offeredProviders.map((card) => (
            <ToolFacts
              key={card.id}
              provider={card}
              method={
                offeredProviders.length > 1
                  ? authName(card.credential)
                  : undefined
              }
              refused={blocked}
              held={unavailable}
              handingOff={handingOff}
            />
          ))
        : (provider || server) && (
            <ToolFacts
              provider={provider}
              server={server}
              refused={blocked}
              held={unavailable && !server}
              signsIn={signsIn}
              canListAccountTools={canListAccountTools}
              mayReadd={!member && !unavailable}
            />
          )}
      {/* The virtual server and its live served tools: one Advanced
          details control, closed, after the tools, unless the drawer holds
          them under its own (advanced false). */}
      {advanced && (virtualServer || served) && (
        <AdvancedDisclosure>
          <AccessAdvanced
            gatewayId={gatewayId}
            server={server}
            canManage={canManage}
          />
        </AdvancedDisclosure>
      )}
    </Box>
  );
}

AccessControl.propTypes = {
  connectionMethod: PropTypes.string,
  offeredProviders: PropTypes.array,
  confirmed: PropTypes.bool,
  handingOff: PropTypes.bool,
  gatewayId: PropTypes.string,
  canManage: PropTypes.bool,
  // A connector this release does not connect: its tools are refused.
  held: PropTypes.bool,
  // The app is not available in this release: a catalog record's tools are
  // shown for what they do, never as allowed.
  unavailable: PropTypes.bool,
  // false: the drawer shows the virtual server under its own Advanced
  // details, so this section has none.
  advanced: PropTypes.bool,
  // The reader is a member, not an Owner or Admin: no MCP > Virtual servers
  // instructions, and the tools line says an admin connects the app.
  member: PropTypes.bool,
  // The member connects the app by signing in themselves: its tools are not
  // waiting for an admin.
  signsIn: PropTypes.bool,
  canListAccountTools: PropTypes.bool,
  provider: PropTypes.shape({
    account_modes: PropTypes.arrayOf(PropTypes.string),
    tools: PropTypes.array,
  }),
  server: PropTypes.shape({
    credential_mode: PropTypes.string,
    server_id: PropTypes.string,
    virtual_server: PropTypes.shape({
      id: PropTypes.string,
      slug: PropTypes.string,
    }),
    tools: PropTypes.array,
  }),
};
